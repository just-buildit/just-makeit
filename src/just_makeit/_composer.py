"""
_composer.py — code generator for ``kind = "composer"`` modules (gh-287).

A composer turns jm from a one-off binding generator into a *templating engine
that composes objects of objects*: from one declarative manifest it emits the
ergonomic OO surface — CPython **types** living in the ``.so`` — that today is
hand-written pure Python (doppler's ``compose.py``). The whole point is a
self-contained extension: a bare ``import`` of the ``.so`` gives ``Synth`` /
``Segment`` / ``Timeline`` / ``Composer``, no forced Python wrapper, with a
take-it-or-leave-it ``.pyi``.

This module is built on the capsule skeleton (gh-286, :mod:`_capsule`). The C
kernels (accumulation / synth / noise-resolve) stay hand-written; everything
around them — the enum int↔string tables (from the ``[[enum]]`` SSOT, gh-285),
the source/segment marshalling, and the OO types — is generated here.

This slice (C2.2.a) emits the enum tables + the **source type** (e.g. ``Synth``)
and its factory functions; the segment / timeline / composer types and the
JSON / CLI faces land in the following slices.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import NamedTuple

from . import _coerce
from . import _gluedoc
from . import _inflight
from . import _outbuf
from . import _config as C
from . import _modplatforms
from ._builtins import require_scope_names
from . import _render as R
from ._report import Refusal
from . import _procglobal
from . import _enumc
from . import _extramethods
from . import _keys
from . import _incpath as INC
from . import _csym as CSYM
from . import _types as T
from ._context._types import kind_doc_default
from ._context._modpath import module_docstring_lines, module_m_doc
from . import _capsule
from ._capsule import scalar_meta
from ._context._parse import (
    _build_ml_doc,
    capsule_new_c as _capsule_new_c,
    capsule_unwrap_c,
    scalar_arg_c,
    scalar_parse_c,
    scalar_raw_locals,
)
from ._context._diagnostics import (
    WHY_C_ARG,
    WHY_C_PARAM,
    WHY_DECL,
    WHY_LOCAL,
    property_declared_raise,
    property_raises_doc,
    pending_error_c,
    reason_raise_c,
    setter_call_c,
)
from ._context._methods import validate_setter_error
from ._docstring import (
    defaulted_ann,
    docstring_literal,
    ClassParam,
    DoxyBlock,
    authored_c_doc,
    authored_doc_lines,
    authored_docstring,
    class_docstring,
    render_numpy_doc,
    render_runtime_doc,
    summary_docstring,
)
from ._pyfmt import reflow_pyi
from ._keys import is_set, truthy

# ── C type / format helpers ──────────────────────────────────────────────────

#: The C scalar types a SOURCE field may declare. Which types, not how they
#: convert: every face converts a field through its `_CTYPE_META` row
#: (`scalar_arg_c`, `scalar_parse_c`, `to_py`). gh-2035: this was a table of
#: format chars beside `_CTYPE_META`'s, and a serializer param looked its
#: type up here with `"i"` as the fallback -- so an `int64_t` was parsed
#: four bytes wide and `-1` reached C as 4294967295. Enum fields cross as
#: Python strings ("s"); a bytes buffer crosses opaquely ("O").
_SOURCE_SCALARS = ("double", "float", "int", "size_t", "uint32_t", "uint64_t")


#: Keys a composer field row legitimately carries -- the registry's set, not
#: a second copy. gh-1236 registered it as the `composer field` vocabulary, so
#: the validator's answer and the "which of your keys jm did not read" clause
#: below are one declaration. Two copies would disagree the first time a key
#: was added, and this message would then name a key as unread that the
#: validator accepts.
_FIELD_KEYS = _keys.COMPOSER_SOURCE_FIELD_KEYS


def _field_fmt(field: dict) -> str:
    """The ``PyArg_ParseTupleAndKeywords`` format char for one source field.

    Raises
    ------
    ValueError
        When the field declares no ``type`` and none of the shapes that stand
        in for one. gh-1234: this indexed ``field["type"]`` unconditionally,
        so a field carrying a key jm does not read on this table -- the report
        wrote `object`, which is an init_param key -- reached here and came out
        as a bare ``KeyError: 'type'`` from inside the renderer. That sends a
        reader looking for a malformed field when the answer is "that key is
        not supported here", and gh-1227 already settled the principle for the
        neighbouring case: say what the name IS before saying what it is not.

        Nothing validates a composer sub-table row, which is why the key got
        this far in silence; that is gh-1236 and is deliberately not fixed by
        this refusal, because a key set derived wrong turns working manifests
        red and deserves to be measured rather than guessed.
    """
    if field.get("_ranged"):
        return "O"  # scalar or (lo, hi) — decoded post-parse
    if field.get("enum"):
        return "s"
    if truthy(field.get("bytes")) or truthy(field.get("complex")):
        return "O"  # opaque: a bytes buffer / a numpy complex64 array
    if _field_is_owned_ptr(field):
        return "O"  # gh-1711: None, its text, or a capsule -- post-parse
    if "type" not in field:
        name = field.get("name", "<unnamed>")
        extra = ", ".join(
            sorted(k for k in field if k not in _FIELD_KEYS and k[0] != "_")
        )
        why = (
            f" It declares {extra}, which jm does not read on a composer "
            f"field."
            if extra
            else ""
        )
        raise ValueError(
            f"composer source field '{name}': no `type`.{why} A field crosses "
            f"as a C scalar, so it needs `type` -- one of "
            f"{', '.join(_SOURCE_SCALARS)} -- or one of the shapes that "
            f"stands in for one: `enum`, `bytes = true`, `complex = true`, or "
            f"an owned pointer (`{'`, `'.join(OWNED_PTR_FNS)}`, gh-1711)."
        )
    if field["type"] not in _SOURCE_SCALARS:
        raise ValueError(
            f"composer source field '{field.get('name', '<unnamed>')}': "
            f'`type = "{field["type"]}"` is not a type a field can cross '
            f"as; jm marshals {', '.join(_SOURCE_SCALARS)}, or use `enum`, "
            f"`bytes = true` or `complex = true`. A pointer the source owns "
            f"is an owned pointer: name {', '.join(OWNED_PTR_FNS)} beside "
            f"it (gh-1711)."
        )
    return T.param_fmt(field["type"])


def _field_is_buffer(field: dict) -> bool:
    """An owned heap array crossing as a Python object — a ``bytes`` pattern or
    a ``complex`` (complex64) stream. Both store a pointer and a length in the
    source struct (see :func:`buffer_members`) and need a free in dealloc."""
    return bool(truthy(field.get("bytes")) or truthy(field.get("complex")))


def buffer_members(field: dict) -> "tuple[str, str]":
    """The two source-struct members an owned array lives in: (pointer, length).

    gh-1184. These were spelled ``<name>`` and ``n_<name>`` inline at every
    site that touches one — the constructor, the getter, the setter, the
    dealloc free, the Segment deep-copy and the JSON serializer — so a source
    field could only ever be a flat pointer/length pair, and a project whose C
    already has a *type* for "a run of bits however produced" had to flatten
    that type's parameters into the source instead.

    ``c_ptr`` / ``c_len`` override either half and may name a path into a
    nested struct::

        [[module.wfm_compose.source.fields]]
        name  = "sync"
        bytes = true
        c_ptr = "sync.bits"    # default: "<name>"
        c_len = "sync.len"     # default: "n_<name>"

    One function rather than six spellings, because the six had already
    drifted: the JSON serializer emitted a hardcoded ``src->bits`` /
    ``src->n_bits`` for a field of ANY name, which is the gh-560 bug the
    deep-copy was fixed for, still live one emitter over.
    """
    n = field["name"]
    return (field.get("c_ptr") or n, field.get("c_len") or f"n_{n}")


def buffer_is_relocated(field: dict) -> bool:
    """True when the field names its own C storage with ``c_ptr``.

    The two sites that *own* the buffer — ``_attach_bytes``, which takes a
    ``uint8_t **``, and ``free`` — then cast. A relocated member is commonly
    ``const``-qualified, because the type it belongs to is written for the
    *borrowing* consumer while the source is the owner (doppler's
    ``wfm_seq_t.bits``), and both of those sites need a non-const lvalue.

    The cast rides on the override rather than on a third key: it is part of
    what "I have taken over the storage location" means, and gating it this
    way leaves every project that does not use ``c_ptr`` rendering
    byte-identically — which matters, because these files are overwritten
    unconditionally and a composer has no sacred fragment to absorb churn.
    """
    return bool(field.get("c_ptr"))


def is_bit_pattern(field: dict) -> bool:
    """True when *field* is a bit array: ``bytes`` with ``bit_pattern``.

    >>> is_bit_pattern({"name": "p", "bytes": True,
    ...                 "coerce": "bit_pattern"})
    True
    >>> is_bit_pattern({"name": "p", "bytes": True})
    False
    """
    return truthy(field.get("bytes")) and field.get("coerce") == "bit_pattern"


#: What a bit_pattern field is, as every refusal of a non-bit element says
#: it (gh-2696).
BIT_ARRAY = "is a bit array, one element per bit (0 or 1)"

#: The C function reading jm's text form of a bit pattern (gh-2706).
BIT_TEXT_FN = "_jm_bit_text"

#: How a face words a character :data:`BIT_TEXT_FN` refuses, after its own
#: prefix (``"<field>: "`` on the Python face, ``"bad --<field>: "`` on the
#: CLI): a ``printf`` format taking the character's index, the character as
#: an ``unsigned char`` and the grammar's reason.
BIT_TEXT_REFUSAL = "character %zu is '%c', %s"


def bit_text_c() -> str:
    """jm's text grammar for a bit pattern, as one C function (gh-2706).

    The one declaration of what text a bytes field reads, emitted
    verbatim into every translation unit that reads it -- the extension's
    ``_attach_bytes`` (a ``bit_pattern`` field's ``str``) and the c-face
    CLI's ``--<field>`` flag -- so the two faces cannot accept different
    text. The CLI had kept its own loop: it read ``0``/``1`` digits only,
    so ``--bits 0xA`` was refused while ``bits="0xA"`` was four bits, and
    before gh-2696 it was read as one 0 bit.

    The grammar: ``0``/``1`` digits, one bit each; or, where *hex* is
    nonzero, ``0x`` / ``0X`` then hex digits, four bits each, MSB first.
    *hex* is zero only for a plain ``bytes`` field's CLI flag (gh-2701):
    the hex spelling is ``bit_pattern``'s alone. The function fills *out*
    (room for ``4 * len`` bits, at least one byte) and returns 1 with
    *n_out* the bit count; on a character it refuses it returns 0 with *at*
    its index and *reason* why, which each face words through
    :data:`BIT_TEXT_REFUSAL`. It touches no Python, so the CLI's pure-C
    unit compiles it too.

    >>> c = bit_text_c()
    >>> c.splitlines()[0].startswith("/*") and BIT_TEXT_FN + "(" in c
    True
    """
    return f"""/* jm's text form of a bit pattern (gh-2706), the one grammar every
 * face reading text for a bytes field shares: 0/1 digits, or (hex
 * nonzero) 0x then hex digits, four bits each, MSB first. Fills out
 * (room for 4 * len bits) and returns 1 with *n_out the bit count, or 0
 * with *at the refused character's index and *reason the reason. */
static int
{BIT_TEXT_FN}(const char *s, size_t len, int hex, uint8_t *out,
             size_t *n_out, size_t *at, const char **reason)
{{
    size_t k = 0;
    if (hex && len >= 2 && s[0] == '0' && (s[1] == 'x' || s[1] == 'X')) {{
        for (size_t i = 2; i < len; i++) {{
            char c = s[i];
            int v = (c >= '0' && c <= '9')   ? c - '0'
                    : (c >= 'a' && c <= 'f') ? c - 'a' + 10
                    : (c >= 'A' && c <= 'F') ? c - 'A' + 10
                                             : -1;
            if (v < 0) {{
                *at     = i;
                *reason = "not a hex digit";
                return 0;
            }}
            for (int b = 0; b < 4; b++)
                out[k++] = (uint8_t)((v >> (3 - b)) & 1);
        }}
    }}
    else {{
        for (size_t i = 0; i < len; i++) {{
            if (s[i] != '0' && s[i] != '1') {{
                *at     = i;
                *reason = hex ? "not 0 or 1 (a bit string is 0/1 "
                                "digits, or 0x and hex digits)"
                              : "not 0 or 1";
                return 0;
            }}
            out[k++] = (uint8_t)(s[i] - '0');
        }}
    }}
    *n_out = k;
    return 1;
}}
"""


def bit_refusal_c(name: str, index: str, value: str, indent: str) -> str:
    """The statement refusing an element of a bit array that is not 0 or 1.

    gh-2696. A ``bit_pattern`` field holds one bit per element, and every
    face that takes one refuses anything else with this one sentence: the
    ``bytes`` and int-sequence branches of ``_attach_bytes`` and the JSON
    reader. ``bytes([8])`` was stored as 8 while ``[8]`` was stored as 1,
    so the two spellings were different field values, and what a stored 8
    meant was up to whatever read it. *name* is the C expression naming
    the field, *index* the element's position and *value* the element,
    each cast to the type its conversion prints.

    >>> print(bit_refusal_c('"data"', "_k", "_buf[_k]", ""))
    PyErr_Format(PyExc_ValueError,
                 "%s is a bit array, one element per bit (0 or 1): "
                 "element %zd is %ld, not a bit; np.unpackbits turns "
                 "octets into bits",
                 "data", (Py_ssize_t)(_k), (long)(_buf[_k]));
    """
    pad = indent + " " * 13
    return (
        f"{indent}PyErr_Format(PyExc_ValueError,\n"
        f'{pad}"%s {BIT_ARRAY}: "\n'
        f'{pad}"element %zd is %ld, not a bit; np.unpackbits turns "\n'
        f'{pad}"octets into bits",\n'
        f"{pad}{name}, (Py_ssize_t)({index}), (long)({value}));"
    )


def coerce_str_fn(field: dict) -> str:
    """The project's C function a field reads a ``str`` through, or ``""``.

    gh-1709. ``coerce = "bit_pattern"`` lets a ``bytes`` field take a
    ``bytes``, a sequence of ints or a ``str``, and the ``str`` was read by a
    grammar of jm's own: ``0``/``1`` digits or ``0x`` hex. A project that
    already has a text form for a bit pattern then has two, which disagree at
    the edges -- the project's accepts what jm's refuses, and jm's accepts
    ``""`` and ``"0x"`` as an empty pattern where the project's refuses them.

    ``coerce_str_fn = "<fn>"`` names the project's reader instead::

        size_t fn(const char *text, uint8_t *out, size_t max_out,
                  const char **reason);

    It is called twice: with ``out = NULL, max_out = 0`` to size the pattern,
    then with a buffer of that many bytes to fill it, one bit per byte. Each
    call returns the number of bits, and 0 is a refusal: ``*why`` (when the
    function set it) becomes the ``ValueError``'s message. A ``bytes`` value
    or a sequence of ints is taken as ``bit_pattern`` always took it.

    The key is per field: one field of a source may use the project's
    grammar while another keeps jm's. It is refused on a field that does not
    coerce, because it would be read by nobody.

    >>> coerce_str_fn({"name": "p", "bytes": True, "coerce": "bit_pattern",
    ...                "coerce_str_fn": "pat_parse"})
    'pat_parse'
    >>> coerce_str_fn({"name": "p", "bytes": True})
    ''
    """
    fn = field.get("coerce_str_fn") or ""
    if fn and not is_bit_pattern(field):
        raise ValueError(
            f"composer field '{field.get('name', '<unnamed>')}': "
            f'`coerce_str_fn = "{fn}"` needs `bytes = true` and '
            '`coerce = "bit_pattern"` -- it is how a bit_pattern field '
            "reads a str, and no other field takes one."
        )
    return fn


def uses_builtin_bit_grammar(fields: "list[dict]") -> bool:
    """True when some source field reads a ``str`` with jm's own grammar.

    gh-1736. That grammar -- ``0``/``1`` digits or ``0x`` hex -- is the
    ``str`` branch of the shared ``_attach_bytes``, and only a
    ``bit_pattern`` field naming no ``coerce_str_fn`` reaches it: a field
    naming one hands its ``str`` to the project before ``_attach_bytes`` is
    called (:func:`_host_attach_c`). When every ``bit_pattern`` field names
    one, the branch is dead code, and a second grammar beside the project's
    -- the thing gh-1709 exists to remove.

    The one predicate for whether the grammar is emitted. ``bytes`` and
    int-sequence coercion is a separate question -- whether any field
    coerces at all -- and a host-read field still needs it.

    >>> uses_builtin_bit_grammar([{"name": "p", "bytes": True,
    ...                            "coerce": "bit_pattern"}])
    True
    >>> uses_builtin_bit_grammar([{"name": "p", "bytes": True,
    ...                            "coerce": "bit_pattern",
    ...                            "coerce_str_fn": "pat_parse"}])
    False
    >>> uses_builtin_bit_grammar([{"name": "p", "bytes": True}])
    False
    """
    return any(is_bit_pattern(f) and not coerce_str_fn(f) for f in fields)


def get_fn(field: dict) -> str:
    """The project's C function a field's Python read goes through, or ``""``.

    gh-2710. A source or segment field's getter read its struct member, so
    a stored value whose default is a sentinel -- doppler's ``window``,
    ``SIZE_MAX`` meaning "the standard's count, ``2 * fs / bandwidth``" --
    read back as the sentinel, not as what the generator will use.
    ``get_fn = "<fn>"`` names the project's resolver::

        <type> fn(const <struct> *, double fs);

    ``<struct>`` is the table's own (``source.struct`` or ``segment.struct``)
    and ``fs`` is the rate the value is read at: the source object's ``fs``,
    or a segment's own ``fs`` field. Only the Python read changes; the
    setter, the constructor keyword, ``to_json``, ``from_json`` and the
    stored member keep the stored value, so a record written and read back
    is unchanged.

    A segment field's function is handed a copy of the segment: its
    scalars, and its sources in ``sources_member`` / ``count_member``
    (gh-2747; :func:`_segment_sources_c`), so a value that depends on a
    source resolves. The source type's own ``fs`` reads the same way
    through ``[module.X.source] fs_get_fn``, the ``get_fn`` of
    :func:`source_fs`'s row (gh-2747).

    The read converts the function's result as it converted the member: by
    the field's ``type``, an enum's int decoded to its name, and a ranged
    field's scalar read (its ``(lo, hi)`` pair, when one is stored, is read
    as stored).

    A ``bytes`` field reads a run of elements, so its function writes them
    (gh-2718)::

        size_t fn(const <struct> *, double fs, uint8_t *out, size_t max);

    It returns the field's length in elements (bits, for a bit pattern) and
    writes at most ``max`` of them, so ``out = NULL, max = 0`` sizes the
    buffer. This is how a member that DESCRIBES its bits reads as them:
    doppler's ``wfm_seq_t`` is a literal (``bits`` non-NULL) or generated
    (``bits`` NULL, ``len`` the length a PN or Gold generator renders), and
    the getter read a generated one as ``None``. ``to_json`` writes a
    generated member (a NULL pointer with a length) through it too, since
    the record has no spelling for the description; a stored run is
    written as stored. A ``complex`` stream or an owned pointer is
    refused: the key would be read by nobody.

    >>> get_fn({"name": "window", "type": "size_t", "get_fn": "win"})
    'win'
    >>> get_fn({"name": "window", "type": "size_t"})
    ''
    """
    fn = field.get("get_fn") or ""
    if fn and (truthy(field.get("complex")) or _field_is_owned_ptr(field)):
        raise Refusal(
            f"composer field '{field.get('name', '<unnamed>')}': "
            f'`get_fn = "{fn}"` reads a scalar through '
            "`<type> fn(const <struct> *, double fs)`, or a `bytes` "
            "field's elements through `size_t fn(const <struct> *, "
            "double fs, uint8_t *out, size_t max)`, and a `complex` or "
            "owned-pointer field has neither read (gh-2710, gh-2718)."
        )
    return fn


def get_fn_prototype(field: dict, struct: str) -> str:
    """The C prototype a field's :func:`get_fn` is declared with.

    A scalar's returns the value at rate ``fs`` (gh-2710); a ``bytes``
    field's writes its elements and returns their count (gh-2718).

    >>> get_fn_prototype({"name": "w", "type": "size_t", "get_fn": "win"},
    ...                  "s_t")
    'size_t win(const s_t *, double);'
    >>> get_fn_prototype({"name": "b", "bytes": True, "get_fn": "rd"},
    ...                  "s_t")
    'size_t rd(const s_t *, double, uint8_t *, size_t);'
    """
    fn = get_fn(field)
    if truthy(field.get("bytes")):
        return f"size_t {fn}(const {struct} *, double, uint8_t *, size_t);"
    return f"{field['type']} {fn}(const {struct} *, double);"


def _bytes_render_c(
    field: dict,
    struct_ptr: str,
    fs: str,
    buf: str,
    oom: str,
    mismatch: str,
    indent: str,
) -> str:
    """The C rendering a ``bytes`` field's :func:`get_fn` into a fresh
    ``uint8_t *<buf>`` of ``size_t <buf>_n`` elements (gh-2718).

    Sized by a first call with ``out = NULL, max = 0``, written by a
    second. A length of 0 leaves *buf* NULL. An allocation that fails runs
    *oom*; a second call returning another length frees *buf*, sets it
    NULL and runs *mismatch*. The one spelling of "call a bytes
    ``get_fn``", for the getter and for ``to_json``.

    >>> print(_bytes_render_c({"name": "b", "bytes": True, "get_fn": "rd"},
    ...       "&s", "fs", "_g", "return NULL;", "return NULL;", ""))
    size_t _g_n = rd(&s, fs, NULL, 0);
    uint8_t *_g = NULL;
    if (_g_n) {
        _g = (uint8_t *)malloc(_g_n);
        if (!_g) {
            return NULL;
        } else if (rd(&s, fs, _g, _g_n) != _g_n) {
            free(_g);
            _g = NULL;
            return NULL;
        }
    }
    """
    fn = get_fn(field)
    text = f"""size_t {buf}_n = {fn}({struct_ptr}, {fs}, NULL, 0);
uint8_t *{buf} = NULL;
if ({buf}_n) {{
    {buf} = (uint8_t *)malloc({buf}_n);
    if (!{buf}) {{
        {oom}
    }} else if ({fn}({struct_ptr}, {fs}, {buf}, {buf}_n) != {buf}_n) {{
        free({buf});
        {buf} = NULL;
        {mismatch}
    }}
}}"""
    return textwrap.indent(text, indent)


def _read_acc(field: dict, stored: str, struct_ptr: str, fs: str) -> str:
    """The C expression a field's Python getter converts (gh-2710): its
    :func:`get_fn` called on *struct_ptr* at rate *fs*, else *stored*.

    >>> _read_acc({"name": "w", "get_fn": "win"}, "self->src.w",
    ...           "&self->src", "self->fs")
    'win(&self->src, self->fs)'
    >>> _read_acc({"name": "w"}, "self->src.w", "&self->src", "self->fs")
    'self->src.w'
    """
    fn = get_fn(field)
    return f"{fn}({struct_ptr}, {fs})" if fn else stored


def _segment_copy_c(
    fields: "list[dict]", dst: str, src: str, indent: str = " " * 8
) -> str:
    """The C copying every segment scalar from *src* to *dst*, one line each.

    *fields* are :func:`_segment_fields` (ranged-annotated); *dst* and *src*
    are member-access prefixes (``"segs[i]."``, ``"seg->"``). A ranged field
    carries its ``<name>_hi`` companion and the shared ``ranged`` bitmask
    across, so a ``(lo, hi)`` draw survives. The one spelling of "a segment
    object as its struct" both directions of the Composer's conversion and
    a segment field's ``get_fn`` snapshot read (gh-2710).

    >>> print(_segment_copy_c([{"name": "n"}, {"name": "o", "_ranged": "R"}],
    ...                       "segs[i].", "seg->"))
            segs[i].n = seg->n;
            segs[i].o = seg->o;
            segs[i].ranged = seg->ranged;
            segs[i].o_hi = seg->o_hi;
    """
    names = [f["name"] for f in fields]
    ranged = [f["name"] for f in fields if f.get("_ranged")]
    if ranged:
        names += ["ranged"] + [f"{n}_hi" for n in ranged]
    return "\n".join(f"{indent}{dst}{n} = {src}{n};" for n in names)


def _segment_sources_fn(cfg: dict, module: str) -> str:
    """The name of the generated C that reads a Segment's sources list as a
    transient source-struct array (:func:`_segment_sources_c`).

    >>> cfg = {"module": {"m": {"segment": {"type_name": "Seg"}}}}
    >>> _segment_sources_fn(cfg, "m")
    '_Seg_sources_c'
    """
    return f"_{C.composer_segment(cfg, module)['type_name']}_sources_c"


def _segment_sources_c(cfg: dict, module: str) -> str:
    """The generated C reading a Segment's ``sources`` list as a transient
    ``<source struct>[]`` (gh-2747).

    The one spelling of "a Segment's sources as the struct's
    ``sources_member`` / ``count_member``", read by both places a segment
    becomes its struct: the Composer's conversion
    (``_build_<backing>_segments``) and a segment field's ``get_fn``
    snapshot, which before gh-2747 carried no sources (``NULL, 0``), so a
    resolver whose answer depends on them -- doppler's ``ofdm`` source
    makes a segment's ``fs`` the channel bandwidth -- could not give it.

    Each element is a SHALLOW copy of the source object's struct: scalars,
    and any ``bytes`` / owned pointer ALIASING the source object's own
    buffer. The caller frees the array, never what it aliases, and keeps
    the list alive while the array is read. The array is never NULL on
    success: an empty list is a one-element allocation with a count of 0,
    as the Composer has always handed its kernel. The list is never NULL
    (gh-2750): a Segment whose ``__init__`` never ran (``Seg.__new__(Seg)``,
    or a subclass whose ``__init__`` skips the base's) holds the empty list
    its ``tp_new`` allocated, so such a segment's ``get_fn`` read gives the
    stored value instead of crashing.

    ``sources`` is the live list its getter returns, so it may hold
    anything a caller assigned. An element that is not the source type is
    a ``TypeError`` naming its index, not a cast: the Composer's
    conversion read every element as a source object before this, and a
    foreign one was undefined behavior. Out of memory is a
    ``MemoryError``. Either way the function returns NULL with the
    exception set and nothing allocated.
    """
    src = C.composer_source(cfg, module)
    seg = C.composer_segment(cfg, module)
    src_t, seg_t, st = src["type_name"], seg["type_name"], src["struct"]
    return f"""/* gh-2747: a {seg_t}'s sources list as a transient {st}[] (*n_out
 * elements, never NULL on success). Each element ALIASES its {src_t}'s
 * buffers: free the array only, and keep the list alive while it is read.
 * NULL with an exception set on a non-{src_t} element or out of memory. */
static {st} *
{_segment_sources_fn(cfg, module)}(PyObject *sources, size_t *n_out)
{{
    /* Never NULL (gh-2750): `__new__` allocates the list, so a Segment
     * whose __init__ never ran has no sources, not a crash. */
    Py_ssize_t ns = PyList_GET_SIZE(sources);
    {st} *srcs = ({st} *)calloc((size_t)(ns ? ns : 1), sizeof *srcs);
    if (!srcs) {{
        PyErr_NoMemory();
        return NULL;
    }}
    for (Py_ssize_t k = 0; k < ns; k++) {{
        PyObject *it = PyList_GET_ITEM(sources, k);
        if (!PyObject_TypeCheck(it, &{src_t}Type)) {{
            free(srcs);
            PyErr_Format(PyExc_TypeError,
                         "{seg_t}.sources[%zd] is not a {src_t}", k);
            return NULL;
        }}
        srcs[k] = (({src_t}Object *)it)->src; /* scalars + aliased bits ptr */
    }}
    *n_out = (size_t)ns;
    return srcs;
}}
"""


def _source_getter_c(tname: str, obj: str, field: dict, body: str) -> str:
    """A source field's Python getter, *body* its statements.

    A field naming :func:`get_fn` reads at a rate, so its body is a
    ``<tname>_read_<name>(<obj> *self, double fs)`` the getter calls with
    the source's own ``fs`` -- and a flat ``Segment`` getter calls with the
    segment's (gh-2717: it read the inner source's attribute, whose ``fs``
    need not be the segment's -- a ``Segment.sum`` source keeps its own,
    and any source is a separate object after construction, gh-2725). *body* spells the rate
    ``fs`` (:func:`_read_acc`). Any other field's getter is *body* itself.

    >>> print(_source_getter_c("Src", "SrcObject", {"name": "w"},
    ...                        "    return x;"))
    static PyObject *
    Src_get_w(SrcObject *self, void *closure)
    {
        (void)closure;
        return x;
    }
    >>> print(_source_getter_c("Src", "SrcObject",
    ...                        {"name": "w", "get_fn": "win"},
    ...                        "    return x;"))
    static PyObject *
    Src_read_w(SrcObject *self, double fs)
    {
        return x;
    }
    static PyObject *
    Src_get_w(SrcObject *self, void *closure)
    {
        (void)closure;
        return Src_read_w(self, self->fs);
    }
    """
    n = field["name"]
    get = f"static PyObject *\n{tname}_get_{n}({obj} *self, void *closure)\n"
    if not get_fn(field):
        return f"{get}{{\n    (void)closure;\n{body}\n}}"
    return (
        f"static PyObject *\n{tname}_read_{n}({obj} *self, double fs)\n"
        f"{{\n{body}\n}}\n"
        f"{get}{{\n    (void)closure;\n"
        f"    return {tname}_read_{n}(self, self->fs);\n}}"
    )


def _get_fn_seams(cfg: dict, module: str) -> "list[_Seam]":
    """The :class:`_Seam` each source / segment field ``get_fn`` names
    (gh-2710), in field order, each declared by :func:`get_fn_prototype`;
    the source's ``fs_get_fn`` (gh-2747) after the source fields, declared
    by the same prototype on :func:`source_fs`'s row.

    Raises
    ------
    Refusal
        A segment field names one but the segment declares no ``fs`` field:
        a segment's getter is handed the segment's own rate, and there is
        none to hand it.
    """
    out: "list[_Seam]" = []
    tables = (
        ("source", C.composer_source(cfg, module), _source_fields),
        ("segment", C.composer_segment(cfg, module), _segment_fields),
    )
    for where, tbl, fields in tables:
        rows = [f for f in fields(cfg, module) if get_fn(f)]
        if where == "source" and tbl.get("fs_get_fn"):
            # gh-2747: the source type's `fs` row, whose `get_fn` is
            # `[module.X.source] fs_get_fn` (:func:`source_fs`).
            rows.append({**source_fs(cfg, module), "_fs_row": True})
        if not rows:
            continue
        names = {f["name"] for f in fields(cfg, module)}
        if where == "segment" and "fs" not in names:
            raise Refusal(
                f"composer `{module}`: segment field "
                f"'{rows[0]['name']}' names `get_fn`, which is handed the "
                "segment's own `fs`, and [module."
                f"{module}.segment] declares no `fs` field (gh-2710)."
            )
        for f in rows:
            fn = get_fn(f)
            if f.get("_fs_row"):
                out.append(
                    _Seam(
                        fn,
                        get_fn_prototype(f, tbl["struct"]),
                        "source `fs` (fs_get_fn)",
                        "/* Read the source's fs from its stored rate"
                        " (fs_get_fn, gh-2747). */",
                    )
                )
                continue
            out.append(
                _Seam(
                    fn,
                    get_fn_prototype(f, tbl["struct"]),
                    f"{where} field `{f['name']}` (get_fn)",
                    _c_comment(
                        f"Write {where} field `{f['name']}` at rate fs: at "
                        "most max elements, returning the count (out NULL, "
                        "max 0 sizes; get_fn, gh-2718)."
                    )
                    if truthy(f.get("bytes"))
                    else f"/* Read {where} field `{f['name']}` at rate fs"
                    " (get_fn, gh-2710). */",
                )
            )
    return out


def set_fn(field: dict, module: str = "", where: str = "") -> str:
    """The project's C function a field's Python setter writes through, or
    ``""`` (gh-2753).

    The mirror of :func:`get_fn`. A source or segment field's setter
    stored the converted value in its own member, so a field that is half
    of a pair could not keep the pair whole: doppler's ``ofdm`` rate is
    ``constellation`` and ``code_rate``, both ``auto`` by default, and
    ``s.code_rate = "3/4"`` on a default source stored half a pair the
    renderer refuses. ``set_fn = "<fn>"`` names the project's writer::

        const char *fn(<struct> *, <type> value);

    ``<struct>`` is the table's own (``source.struct`` or
    ``segment.struct``) and ``<type>`` the field's ``type`` (an enum's is
    its index type). The function returns ``NULL`` after it has written --
    the field, and any sibling member it must fix to keep the struct
    whole -- or a static sentence, which the setter raises as
    ``ValueError``. On a sentence the function must leave the struct as it
    was: the generated setter stores nothing itself, so there is nothing
    for it to undo (gh-2214's rule: a write's C status is read, never
    discarded).

    The setter converts and checks first, as it always has -- the
    declared type's range, an enum's string to its index -- so the
    function is handed a value of the member's type only. The constructor,
    ``from_json`` and the record do NOT call it: they set every field at
    once, and keep their own refusal of a struct that is not whole.

    Refused on a field with no single value to hand over: a ``bytes`` or
    ``complex`` run, an owned pointer (each assigned through its own
    replace path) and a ranged field, whose value may be a ``(lo, hi)``
    pair. A ranged field is refused rather than called on its scalar
    branch only, since a setter that wrote through the project's C for
    one spelling of a value and around it for the other would keep the
    pair whole only some of the time.

    *module* and *where* (``"source"`` or ``"segment"``) name the row in
    the refusal; a caller that has already checked the row may omit them.

    Raises
    ------
    Refusal
        *field* names ``set_fn`` and is ``bytes``, ``complex``, an owned
        pointer or ranged.

    >>> set_fn({"name": "rate", "type": "int", "set_fn": "set_rate"})
    'set_rate'
    >>> set_fn({"name": "rate", "type": "int"})
    ''
    """
    fn = field.get("set_fn") or ""
    if not fn:
        return ""
    kind = (
        "a `bytes`"
        if truthy(field.get("bytes"))
        else "a `complex`"
        if truthy(field.get("complex"))
        else "an owned-pointer"
        if _field_is_owned_ptr(field)
        else "a ranged"
        if field.get("_ranged")
        else ""
    )
    if kind:
        row = f"{where} field" if where else "field"
        at = f"composer `{module}` {row}" if module else f"composer {row}"
        raise Refusal(
            f"{at} '{field.get('name', '<unnamed>')}': "
            f'`set_fn = "{fn}"` writes one value through '
            "`const char *fn(<struct> *, <type> value)`, and "
            f"{kind} field has no single value to hand it (gh-2753)."
        )
    return fn


def set_fn_prototype(field: dict, struct: str) -> str:
    """The C prototype a field's :func:`set_fn` is declared with (gh-2753).

    >>> set_fn_prototype({"name": "r", "type": "int", "set_fn": "set_r"},
    ...                  "s_t")
    'const char *set_r(s_t *, int);'
    """
    return f"const char *{set_fn(field)}({struct} *, {field['type']});"


def _gen_wait_c(indent: str = "    ") -> str:
    """The wait before a source setter commits: no GIL-free ``steps()`` on
    this source still running (gh-2272), ``return -1;`` with MemoryError
    when no lock could be had and nothing has been changed.

    >>> print(_gen_wait_c(), end="")
        /* gh-2272: a GIL-free call may still be running on this
           object; new ones are refused from here, so wait for those. */
        if (jm_inflight_wait(&self->_jm_inflight) < 0) {
            return -1;
        }
    """
    return _inflight.wait("self", "return -1;", indent)


def _gen_drop_c(destroy_fn: str, indent: str = "    ") -> str:
    """Drop the cached generator, built from the config being replaced; the
    next ``steps()`` builds it again from the new one (gh-2758).

    The ONE spelling of the drop, shared by ``tp_init``, every
    ``_replace_<name>`` and every field / ``fs`` setter, so a writer of a
    source cannot leave a generator its own value no longer describes.

    >>> print(_gen_drop_c("g_destroy"), end="")
        if (self->_gen) {
            g_destroy(self->_gen);
            self->_gen = NULL;
        }
    """
    return (
        f"{indent}if (self->_gen) {{\n"
        f"{indent}    {destroy_fn}(self->_gen);\n"
        f"{indent}    self->_gen = NULL;\n"
        f"{indent}}}\n"
    )


def _store_c(
    field: dict,
    member: str,
    struct_ptr: str,
    value: str,
    struct: str = "",
    check: str = "",
    gen_destroy: str = "",
) -> str:
    """The setter statements that store *value*, the field's converted C
    value: through :func:`set_fn` on *struct_ptr* when the field names one,
    raising its sentence as ``ValueError`` (gh-2753), else assigned to
    *member*. Indented for a setter body; ``return -1;`` on a refusal.

    gh-2856: with *check* -- :func:`check_c`'s block against ``&_jm_copy`` -- a
    field without ``set_fn`` is written to ``_jm_copy``, a copy of the *struct*
    *struct_ptr* points at, which is checked and committed only when the
    check passes. A field with ``set_fn`` ignores *check*: the project's
    writer owns the struct's wholeness.

    >>> print(_store_c({"name": "r"}, "self->src.r", "&self->src", "_i"))
        self->src.r = _i;
    >>> print(_store_c({"name": "r", "type": "int", "set_fn": "set_r"},
    ...                "self->src.r", "&self->src", "_i"))
        const char *_why = set_r(&self->src, _i);
        if (_why) {
            PyErr_SetString(PyExc_ValueError, _why);
            return -1;
        }
    >>> print(_store_c({"name": "r"}, "self->src.r", "&self->src", "_i",
    ...                "s_t", "    CHECK(&_jm_copy);\\n"))
        s_t _jm_copy = self->src;
        _jm_copy.r = _i;
        CHECK(&_jm_copy);
        self->src = _jm_copy;

    gh-2758: with *gen_destroy* -- the destroy function of the generator a
    ``generates`` source caches -- the store first waits for a running
    ``steps()`` (the conversion is done, so nothing yields from here), and
    once it has WRITTEN drops the generator, so the next ``steps()`` builds
    it from the new value. A refused ``set_fn`` writes nothing, so it drops
    nothing and the generator keeps its place.

    >>> print(_store_c({"name": "r"}, "self->src.r", "&self->src", "_i",
    ...                gen_destroy="g_destroy"))
        /* gh-2272: a GIL-free call may still be running on this
           object; new ones are refused from here, so wait for those. */
        if (jm_inflight_wait(&self->_jm_inflight) < 0) {
            return -1;
        }
        self->src.r = _i;
        if (self->_gen) {
            g_destroy(self->_gen);
            self->_gen = NULL;
        }
    """
    fn = set_fn(field)
    wait = _gen_wait_c() if gen_destroy else ""
    drop = _gen_drop_c(gen_destroy).rstrip("\n") if gen_destroy else ""
    tail = "\n" + drop if drop else ""
    if not fn and check:
        live = struct_ptr.removeprefix("&")
        copy = "_jm_copy" + member.removeprefix(live)
        return (
            f"    {struct} _jm_copy = {live};\n"
            f"    {copy} = {value};\n"
            f"{check}{wait}"
            f"    {live} = _jm_copy;" + tail
        )
    if not fn:
        return f"{wait}    {member} = {value};" + tail
    return (
        f"{wait}    const char *_why = {fn}({struct_ptr}, {value});\n"
        "    if (_why) {\n"
        "        PyErr_SetString(PyExc_ValueError, _why);\n"
        "        return -1;\n"
        "    }" + tail
    )


def _set_fn_seams(cfg: dict, module: str) -> "list[_Seam]":
    """The :class:`_Seam` each source / segment field ``set_fn`` names
    (gh-2753), in field order, each declared by :func:`set_fn_prototype`.

    Raises
    ------
    Refusal
        A field names one on a kind :func:`set_fn` refuses.
    """
    out: "list[_Seam]" = []
    tables = (
        ("source", C.composer_source(cfg, module), _source_fields),
        ("segment", C.composer_segment(cfg, module), _segment_fields),
    )
    for where, tbl, fields in tables:
        for f in fields(cfg, module):
            fn = set_fn(f, module, where)
            if not fn:
                continue
            out.append(
                _Seam(
                    fn,
                    set_fn_prototype(f, tbl["struct"]),
                    f"{where} field `{f['name']}` (set_fn)",
                    _c_comment(
                        f"Write {where} field `{f['name']}` and any sibling "
                        "it fixes: NULL after writing, or a static "
                        "sentence raised as ValueError with the struct "
                        "untouched (set_fn, gh-2753)."
                    ),
                )
            )
    return out


def set_fn_errors(cfg: dict) -> "list[str]":
    """Every composer field ``set_fn`` jm cannot call (gh-2753).

    Asked at load (`_config.load`), so a ``set_fn`` on a field with no
    single value -- ``bytes``, ``complex``, an owned pointer, or a ranged
    field -- stops before anything is written, with :func:`set_fn`'s
    sentence naming the field and why. The render refuses the same rows
    through the same function, so a manifest built in memory is held to
    it too.

    Examples
    --------
    >>> cfg = {"module": {"m": {"kind": "composer", "source": {
    ...     "fields": [{"name": "f", "type": "double", "set_fn": "w"}],
    ...     "ranged": [{"name": "f", "flag": "R_F"}]}}}}
    >>> print(set_fn_errors(cfg)[0])  # doctest: +ELLIPSIS
    composer `m` source field 'f': `set_fn = "w"` ... a ranged field ...

    A segment field carrying owned-pointer keys gets gh-1711's refusal
    instead, which says where the field belongs (``source.fields``):
    ``set_fn`` is not what is wrong with it.
    """
    errors: list[str] = []
    for mod in C.modules(cfg):
        if not C.is_composer_module(cfg, mod):
            continue
        tables = (
            ("source", C.composer_source(cfg, mod)),
            ("segment", C.composer_segment(cfg, mod)),
        )
        for where, tbl in tables:
            fields = list(tbl.get("fields", []))
            # Only a table that names `set_fn` is read here: the ranged map
            # is the renderer's to refuse, so a manifest with no `set_fn`
            # loads exactly as it did before gh-2753.
            if not any(f.get("set_fn") for f in fields):
                continue
            rows = _annotate_ranged(fields, _ranged_map(tbl))
            if where == "segment":
                try:
                    _segment_fields(cfg, mod)  # gh-1711 refuses first
                except ValueError as e:
                    errors.append(str(e))
                    continue
            for f in rows:
                try:
                    set_fn(f, mod, where)
                except Refusal as e:
                    errors.append(str(e))
    return errors


def check_fn(cfg: dict, module: str) -> str:
    """The project's whole-struct validator of *module*'s source, or ``""``
    (gh-2856).

    ``[module.X.source] check_fn = "<fn>"`` names::

        const char *fn(const <source.struct> *);

    which returns ``NULL`` when the struct is whole, or a static sentence
    saying why it is not. Every face that writes source fields WITHOUT
    going through a field's :func:`set_fn` calls it, through the one
    emitter :func:`check_c`: the source type's constructor (and so a
    factory and the inline ``Segment``), each plain property setter, the
    generic JSON record (``from_json`` / ``from_file``), a delegated
    ``from_json_fn`` / ``from_file_fn`` (every source of the state it
    built) and the c-face CLI. A sentence is raised as ``ValueError`` (the
    CLI prints it and exits 2).

    A field naming ``set_fn`` calls only ``set_fn``: the project's writer
    owns the struct's wholeness there, and is documented to write through
    the same check, so jm does not call this again after it. A plain
    setter -- one without ``set_fn`` -- writes to a COPY of the struct,
    calls this on the copy, and commits only on ``NULL``, so a refused
    assignment leaves the source as it was.

    This is not ``bridge_error_fn``, which is the full build check and
    refuses a source that is valid but not yet complete (no data, no
    rate); and not ``create_why``, a switch on a create function's arity
    that a source does not have (gh-1722, gh-1755).

    Raises
    ------
    Refusal
        The key is set to something other than a function name.

    Examples
    --------
    >>> cfg = {"module": {"m": {"source": {"check_fn": "src_why"}}}}
    >>> check_fn(cfg, "m")
    'src_why'
    >>> check_fn({"module": {"m": {"source": {}}}}, "m")
    ''
    """
    fn = C.composer_source(cfg, module).get("check_fn", "")
    if not isinstance(fn, str):
        raise Refusal(_check_fn_type_error(module, fn))
    return fn


def _check_fn_type_error(module: str, fn: object) -> str:
    """The refusal of a ``check_fn`` that is not a function name."""
    return (
        f"composer `{module}` [module.{module}.source]: `check_fn` names "
        "the project's `const char *fn(const <source.struct> *)`, so it "
        f"is a string; got {fn!r} (gh-2856)."
    )


def check_fn_prototype(cfg: dict, module: str) -> str:
    """The C prototype :func:`check_fn` is declared with in the bridge
    header (gh-2856).

    >>> cfg = {"module": {"m": {"source": {"struct": "s_t",
    ...                                    "check_fn": "s_why"}}}}
    >>> check_fn_prototype(cfg, "m")
    'const char *s_why(const s_t *);'
    """
    src = C.composer_source(cfg, module)
    return f"const char *{check_fn(cfg, module)}(const {src['struct']} *);"


def check_c(
    cfg: dict,
    module: str,
    struct_ptr: str,
    fail: str,
    indent: str = "    ",
    *,
    c_face: bool = False,
) -> str:
    """The ONE emitter of a call to :func:`check_fn` (gh-2856): every
    write face renders its check through this, so they cannot disagree on
    what a sentence means.

    A block that calls the function on *struct_ptr* and, on a sentence,
    reports it -- ``ValueError`` on a Python face, a line on stderr on the
    c-face CLI (*c_face*) -- then runs *fail*, the face's own release and
    exit. Empty when the source names no ``check_fn``, so a composer
    without one renders as it always did. Every line is prefixed with
    *indent* and ends in a newline.

    Examples
    --------
    >>> cfg = {"module": {"m": {"source": {"check_fn": "s_why"}}}}
    >>> print(check_c(cfg, "m", "&_c", "return -1;"), end="")
        {
            const char *_chk = s_why(&_c);
            if (_chk) {
                PyErr_SetString(PyExc_ValueError, _chk);
                return -1;
            }
        }
    >>> check_c({"module": {"m": {"source": {}}}}, "m", "&_c", "return -1;")
    ''
    """
    fn = check_fn(cfg, module)
    if not fn:
        return ""
    report = (
        'fprintf(stderr, "%s\\n", _chk);'
        if c_face
        else "PyErr_SetString(PyExc_ValueError, _chk);"
    )
    lines = [
        "{",
        f"    const char *_chk = {fn}({struct_ptr});",
        "    if (_chk) {",
        f"        {report}",
        *(f"        {ln}" for ln in fail.splitlines()),
        "    }",
        "}",
    ]
    return "".join(f"{indent}{ln}\n" for ln in lines)


def _check_state_c(
    cfg: dict,
    module: str,
    state: str,
    fail: str,
    indent: str = "    ",
    *,
    c_face: bool = False,
) -> str:
    """:func:`check_c` over every source of a built composer *state*
    (gh-2856): the check a delegated reader (``from_json_fn`` /
    ``from_file_fn``) gets, since jm sees its sources only once the
    project's C has built them. Read back through the backing's
    ``<sym>_segments``, as ``to_json`` reads them. Empty without a
    ``check_fn``.
    """
    if not check_fn(cfg, module):
        return ""
    sym = CSYM.backing_stem(cfg, C.capsule_backing(cfg, module))
    seg = C.composer_segment(cfg, module)
    srcs = seg.get("sources_member", "sources")
    count = seg.get("count_member", "n_sources")
    inner = check_c(
        cfg,
        module,
        f"&_cs[_ci].{srcs}[_ck]",
        fail,
        "            ",
        c_face=c_face,
    )
    body = (
        "{\n"
        "    size_t _cn;\n"
        "    int _cr = 0, _cc = 0;\n"
        f"    const {seg['struct']} *_cs =\n"
        f"        {sym}_segments({state}, &_cn, &_cr, &_cc);\n"
        "    for (size_t _ci = 0; _ci < _cn; _ci++)\n"
        f"        for (size_t _ck = 0; _ck < _cs[_ci].{count}; _ck++)\n"
        + inner
        + "}"
    )
    return "".join(f"{indent}{ln}\n" for ln in body.splitlines())


def fs_check_fn(cfg: dict, module: str) -> str:
    """The project's check of a source's own ``fs`` against its segment's,
    or ``""`` (gh-3119).

    ``[module.X.source] fs_check_fn = "<fn>"`` names::

        const char *fn(const <source.struct> *, double fs,
                       double segment_fs);

    which returns ``NULL`` when the two rates agree, or a sentence saying
    why they do not, raised as ``ValueError``. The sentence is copied before
    jm calls anything else, so it may live in a thread-local buffer the
    function formats the rates into.

    A source object's ``fs`` is not a member of the source struct, so the
    struct array a composer is built from has only the segment's, and a
    source whose own rate says otherwise was rendered at the segment's in
    silence. The Composer's conversion (``_build_<backing>_segments``) is
    the one place both are in hand, so it is the one caller: every segment
    is checked as a composer is built from it, whenever and however either
    ``fs`` was assigned.

    A source whose rate jm filled in from the segment is handed the
    segment's current one (:func:`_fs_follows_c`), so the function never
    sees a rate nobody gave.

    ``fs`` is the STORED rate, not what ``fs_get_fn`` reads it as: a
    resolver may answer with a rate nobody gave (doppler's ``ofdm`` source,
    its bandwidth), and a check on that would refuse correct code. Which
    stored value means "unset" is the project's to say.

    Not an argument more on :func:`check_fn`: that one validates a source
    alone, on every face that writes one, where there is no segment yet.

    Examples
    --------
    >>> cfg = {"module": {"m": {"source": {"fs_check_fn": "src_fs_why"}}}}
    >>> fs_check_fn(cfg, "m")
    'src_fs_why'
    >>> fs_check_fn({"module": {"m": {"source": {}}}}, "m")
    ''
    """
    return C.composer_source(cfg, module).get("fs_check_fn", "")


def fs_check_fn_prototype(cfg: dict, module: str) -> str:
    """The C prototype :func:`fs_check_fn` is declared with in the bridge
    header (gh-3119).

    >>> cfg = {"module": {"m": {"source": {"struct": "s_t",
    ...                                    "fs_check_fn": "s_fs_why"}}}}
    >>> fs_check_fn_prototype(cfg, "m")
    'const char *s_fs_why(const s_t *, double, double);'
    """
    src = C.composer_source(cfg, module)
    return (
        f"const char *{fs_check_fn(cfg, module)}"
        f"(const {src['struct']} *, double, double);"
    )


def _fs_follows_c(cfg: dict, module: str, text: str) -> str:
    """*text*, C that keeps a source object's ``_jm_fs_follows``, or ``""``
    when no :func:`fs_check_fn` reads it (gh-3119).

    The mark says jm filled the source's ``fs`` in from its segment's, and
    nobody gave it: the source an inline ``Segment(...)`` builds, and each
    one a composer's read-back rebuilds. Such a source follows its segment,
    so assigning only ``seg.fs`` afterwards is not a contradiction. The
    source's constructor and its ``fs`` setter clear the mark: from then on
    the rate is one somebody gave.

    >>> cfg = {"module": {"m": {"source": {"fs_check_fn": "w"}}}}
    >>> _fs_follows_c(cfg, "m", "x = 1;"), _fs_follows_c(
    ...     {"module": {"m": {"source": {}}}}, "m", "x = 1;")
    ('x = 1;', '')
    """
    return text if fs_check_fn(cfg, module) else ""


def _fs_check_c(cfg: dict, module: str) -> str:
    """The Composer conversion's call to :func:`fs_check_fn` over the
    sources of segment ``i`` (gh-3119), or ``""`` without one.

    Rendered after ``srcs`` is the segment's, so a refusal frees segments
    ``0..i``. Every element was type-checked as ``srcs`` was built and no
    Python has run since, so the cast reads a source object.
    """
    fn = fs_check_fn(cfg, module)
    if not fn:
        return ""
    src_t = C.composer_source(cfg, module)["type_name"]
    seg = C.composer_segment(cfg, module)
    member = seg.get("sources_member", "sources")
    return f"""        /* gh-3119: each source's own stored fs against its segment's. A
         * source whose fs jm filled in follows its segment's. */
        for (size_t k = 0; k < ns; k++) {{
            const {src_t}Object *_so = (const {src_t}Object *)
                PyList_GET_ITEM(seg->sources, (Py_ssize_t)k);
            const char *_chk = {fn}(
                &srcs[k],
                _so->_jm_fs_follows ? (double)seg->fs : _so->fs,
                (double)seg->fs);
            if (_chk) {{
                PyErr_SetString(PyExc_ValueError, _chk);
                for (Py_ssize_t j = 0; j <= i; j++)
                    free(segs[j].{member});
                free(segs);
                return NULL;
            }}
        }}
"""


def fs_check_fn_errors(cfg: dict) -> "list[str]":
    """Every composer ``fs_check_fn`` jm cannot call (gh-3119).

    Asked at load, beside :func:`check_fn_errors` and for its reasons: a
    value that is not a function name, the key anywhere but
    ``[module.X.source]``, and a segment that declares no ``fs`` field, so
    there is no rate to hand over.

    Examples
    --------
    >>> cfg = {"module": {"m": {"kind": "composer",
    ...     "segment": {"fs_check_fn": "w"}, "source": {"fs_check_fn": 3}}}}
    >>> for e in fs_check_fn_errors(cfg):
    ...     print(e)  # doctest: +ELLIPSIS
    composer `m` [module.m.source]: `fs_check_fn` ... got 3 (gh-3119).
    composer `m`: `fs_check_fn` is handed ... no `fs` field (gh-3119).
    composer `m`: `fs_check_fn` is read on [module.m.source] only ... \
found at [module.m.segment] (gh-3119).
    """
    errors: list[str] = []
    for mod in C.modules(cfg):
        if not C.is_composer_module(cfg, mod):
            continue
        tbl = cfg.get("module", {}).get(mod, {})
        at = f"module.{mod}"
        fn = (tbl.get("source") or {}).get("fs_check_fn", "")
        if not isinstance(fn, str):
            errors.append(
                f"composer `{mod}` [{at}.source]: `fs_check_fn` names the "
                "project's `const char *fn(const <source.struct> *, double "
                "fs, double segment_fs)`, so it is a string; got "
                f"{fn!r} (gh-3119)."
            )
        seg_fields = (tbl.get("segment") or {}).get("fields") or []
        if fn and not any(f.get("name") == "fs" for f in seg_fields):
            errors.append(
                f"composer `{mod}`: `fs_check_fn` is handed the segment's "
                f"own `fs`, and [{at}.segment] declares no `fs` field "
                "(gh-3119)."
            )
        errors.extend(
            f"composer `{mod}`: `fs_check_fn` is read on [{at}.source] only "
            "-- it is called for each source of a segment -- and was found "
            f"at [{where}] (gh-3119)."
            for where in _key_paths(tbl, "fs_check_fn", at)
            if where != f"{at}.source"
        )
    return errors


def check_fn_errors(cfg: dict) -> "list[str]":
    """Every composer ``check_fn`` jm cannot call (gh-2856).

    Asked at load (`_config.load`). The key is read on ``[module.X.source]``
    alone -- the source struct is what the function validates -- so a
    ``check_fn`` anywhere else in a composer module's tables (the segment,
    ``source.generates``, a field row) is refused naming where it is,
    rather than warned about as an unknown key and never called; and one
    that is not a string is refused naming its value.

    Examples
    --------
    >>> cfg = {"module": {"m": {"kind": "composer",
    ...     "segment": {"check_fn": "w"}, "source": {"check_fn": 3}}}}
    >>> for e in check_fn_errors(cfg):
    ...     print(e)  # doctest: +ELLIPSIS
    composer `m` [module.m.source]: `check_fn` ... got 3 (gh-2856).
    composer `m`: `check_fn` is read on [module.m.source] only ... \
found at [module.m.segment] (gh-2856).
    """
    errors: list[str] = []
    for mod in C.modules(cfg):
        if not C.is_composer_module(cfg, mod):
            continue
        tbl = cfg.get("module", {}).get(mod, {})
        fn = (tbl.get("source") or {}).get("check_fn", "")
        if not isinstance(fn, str):
            errors.append(_check_fn_type_error(mod, fn))
        for where in _key_paths(tbl, "check_fn", f"module.{mod}"):
            if where == f"module.{mod}.source":
                continue
            errors.append(
                f"composer `{mod}`: `check_fn` is read on "
                f"[module.{mod}.source] only -- it validates the whole "
                "source struct -- and was found at "
                f"[{where}] (gh-2856)."
            )
    return errors


def _key_paths(node: object, key: str, at: str) -> "list[str]":
    """The dotted path of every table under *node* that carries *key*."""
    out: list[str] = []
    if isinstance(node, dict):
        if key in node:
            out.append(at)
        for k, v in node.items():
            out += _key_paths(v, key, f"{at}.{k}")
    elif isinstance(node, list):
        for v in node:
            out += _key_paths(v, key, f"{at}[]")
    return out


def host_coercer(fn: str) -> str:
    """The generated static that reads a ``str`` through the project's *fn*.

    gh-1736: named by the FUNCTION, not the field, so the fields naming one
    function share one helper -- named by the field, doppler's four fields
    naming ``dp_wfm_field_bits`` got four byte-identical copies.
    :func:`_host_attach_c` defines it, and each field's constructor and
    setter call it, both through this one name.

    >>> host_coercer("pat_parse")
    '_coerce_pat_parse'
    """
    return f"_coerce_{fn}"


def _c_comment(text: str, first: str = "/* ", close: bool = True) -> str:
    """*text* as C comment lines that fit 79 columns (gh-1736).

    A generated comment that interpolates a name -- a module, a field list,
    a function -- is as wide as the name, so it is wrapped here rather than
    broken by hand at a column only the example names fit. *first* leads the
    first line and `` * `` each continuation. Wrapped at 76 so the closing
    `` */`` always fits; *close* false leaves the comment open, for a banner
    that goes on. A single word wider than the line is left whole.

    >>> print(_c_comment("word " * 15 + "end"))
    /* word word word word word word word word word word word word word word
     * word end */
    >>> print(_c_comment("title", first=" * ", close=False))
     * title
    """
    lines = textwrap.wrap(
        text,
        width=76,
        initial_indent=first,
        subsequent_indent=" * ",
        break_long_words=False,
        break_on_hyphens=False,
    )
    if close:
        lines[-1] += " */"
    return "\n".join(lines)


def _host_attach_c(fn: str) -> str:
    """The attach for every field whose ``str`` is read by *fn* (gh-1709).

    A ``str`` is sized by one call and filled by a second, and only then
    replaces the field's buffer, so a refused value leaves the old pattern in
    place. Anything else -- ``None``, ``bytes``, a sequence of ints -- goes to
    ``_attach_bytes``, the one attach every bytes field shares. A refusal's
    ``why`` is raised as the ``ValueError``'s message; a function that sets
    none gets a message naming it.

    One per distinct *fn* (gh-1736): the body names no field, because each
    caller passes its own destination -- and its own name, which
    ``_attach_bytes`` refuses a non-bit element by (gh-2696).
    """
    doc = _c_comment(
        f"A str is read by the project's {fn}() (coerce_str_fn, gh-1709) "
        "-- sized, then filled; 0 is a refusal and *why its reason. "
        "Anything else is _attach_bytes's."
    )
    return f"""
{doc}
static int
{host_coercer(fn)}(uint8_t **dst, size_t *n_dst, PyObject *obj,
{" " * len(host_coercer(fn))} const char *bits)
{{
    if (!obj || !PyUnicode_Check(obj))
        return _attach_bytes(dst, n_dst, obj, bits);
    Py_ssize_t slen;
    const char *s = PyUnicode_AsUTF8AndSize(obj, &slen);
    if (!s)
        return 0;
    if (strlen(s) != (size_t)slen) {{
        PyErr_SetString(PyExc_ValueError, "embedded null character");
        return 0;
    }}
    const char *why = NULL;
    uint8_t *buf = NULL;
    size_t nb = {fn}(s, NULL, 0, &why);
    if (nb) {{
        buf = (uint8_t *)malloc(nb);
        if (!buf) {{ PyErr_NoMemory(); return 0; }}
        why = NULL;
        nb = {fn}(s, buf, nb, &why);
    }}
    if (!nb) {{
        free(buf);
        PyErr_SetString(PyExc_ValueError,
                        why ? why : "{fn}() refused the text");
        return 0;
    }}
    free(*dst);
    *dst   = buf;
    *n_dst = nb;
    return 1;
}}
"""


#: gh-1711: the four host functions an owned-pointer field names; declaring
#: any of them is what makes a field one. Read from the registry, so the
#: vocabulary, the writer and this renderer are one list.
OWNED_PTR_FNS = _keys.COMPOSER_OWNED_PTR_FNS

#: Keys that describe some other field shape, so they cannot sit beside an
#: owned pointer. `c_len` is here because the pointer carries no length.
_OWNED_PTR_EXCLUSIVE = (
    "bytes",
    "complex",
    "enum",
    "c_len",
    "coerce",
    "aliases",
    "default",
)


class OwnedPtr(NamedTuple):
    """One owned-pointer field, resolved (gh-1711).

    ``member`` is the source-struct member (``c_ptr``, default the field
    name). ``ctype`` is the MUTABLE pointer type (``T *``): the member is
    commonly ``const T *``, because the struct is written for a borrowing
    consumer, while the source owns the value and must hand it to
    ``free_fn`` -- the same asymmetry :func:`buffer_is_relocated` casts for.
    ``capsule`` is empty for a text-only field; ``py_class`` / ``py_import``
    are empty unless the field names an ``object``. ``parse_why`` says
    ``parse_fn`` takes a trailing ``const char **why`` (gh-1735).
    """

    member: str
    ctype: str
    capsule: str
    header: str
    py_class: str
    py_import: str
    copy_fn: str
    free_fn: str
    parse_fn: str
    format_fn: str
    parse_why: bool = False


def _field_is_owned_ptr(field: dict) -> bool:
    """A field holding a pointer the source owns and frees (gh-1711).

    ANY owned-pointer key makes it one, not only a function: an `object` or
    `capsule` written alone is then refused by :func:`owned_ptr` naming the
    four functions it lacks, instead of reaching the scalar path as a field
    with no `type`.
    """
    return any(is_set(field, k) for k in _keys.COMPOSER_OWNED_PTR_KEYS)


def owned_ptr(cfg: dict, field: dict) -> OwnedPtr:
    """Resolve an owned-pointer source field, or refuse it naming the fix.

    The input half extends the capsule triangle rather than inventing a
    route: ``object = "<comp>[.<Class>]"`` resolves the pointer type, the
    capsule name, the header and the ``.pyi`` class exactly as it does for
    an init_param (gh-1224, :func:`_config.resolve_object_ref`), and the
    gh-790 spelling -- ``type`` + ``capsule`` + ``header`` written out --
    names a pointer no jm object publishes. Neither is required: a field
    with only ``type`` is bound from its text form alone.

    Raises
    ------
    Refusal
        A function missing from :data:`OWNED_PTR_FNS`, a key that belongs to
        another field shape, both ``object`` and ``capsule``, or a ``type``
        that is not a pointer.
    """
    name = field.get("name", "<unnamed>")
    where = f"composer source field '{name}'"
    missing = [k for k in OWNED_PTR_FNS if not is_set(field, k)]
    if missing:
        # Name the keys the author wrote (gh-1227): they are what made this
        # an owned pointer, and a message about functions alone would not
        # say why a field with `object` on it needs any.
        wrote = [k for k in _keys.COMPOSER_OWNED_PTR_KEYS if is_set(field, k)]
        raise Refusal(
            f"{where}: `{'`, `'.join(wrote)}` declares an owned pointer, "
            f"which names all four host functions "
            f"-- {', '.join(OWNED_PTR_FNS)} -- and this one lacks "
            f"{', '.join(missing)}. Each face calls one of them: binding "
            f"and rebuilding copy, the source frees, text and the record "
            f"parse and format (gh-1711)."
        )
    clash = [k for k in _OWNED_PTR_EXCLUSIVE if k in field]
    if clash:
        raise Refusal(
            f"{where}: {', '.join(clash)} cannot sit beside an owned "
            f"pointer; those keys describe another field shape."
        )
    ref = field.get("object", "")
    if ref and field.get("capsule"):
        raise Refusal(
            f"{where}: `object` and `capsule` cannot both be declared -- "
            f"`object = '{ref}'` derives the capsule name from the "
            f"referenced component. Drop the `capsule` key."
        )
    cls = imp = ""
    if ref:
        ctype, capsule, header, cls = C.resolve_object_ref(cfg, ref)
        imp = C.object_ref_import(cfg, ref)
        # The stub is not at the package root, so the resolver's relative
        # import is spelled from the package instead.
        if imp.startswith("from ."):
            imp = f"from {C.project_name(cfg)}." + imp[len("from .") :]
        ctype = field.get("type") or ctype
        header = field.get("header") or header
    else:
        ctype = field.get("type", "")
        capsule = field.get("capsule", "")
        header = field.get("header", "")
    ctype = " ".join(str(ctype).split())
    if not ctype.endswith("*"):
        raise Refusal(
            f"{where}: an owned pointer needs a pointer `type` (`T *`), or "
            f"an `object` it resolves from; got {ctype!r}."
        )
    if ctype.startswith("const "):
        ctype = ctype[len("const ") :]
    return OwnedPtr(
        member=field.get("c_ptr") or field["name"],
        ctype=ctype,
        capsule=str(capsule),
        header=str(header),
        py_class=str(cls),
        py_import=imp,
        copy_fn=field["copy_fn"],
        free_fn=field["free_fn"],
        parse_fn=field["parse_fn"],
        format_fn=field["format_fn"],
        parse_why=truthy(field.get("parse_why")),
    )


def _owned_ptr_parse_call(p: OwnedPtr, text: str, why: str) -> str:
    """The call to an owned pointer's ``parse_fn`` -- the one spelling every
    face that reads its text form uses (gh-1735).

    Under ``parse_why`` the reader has the reason-naming signature
    ``T *parse_fn(const char *, const char **reason)`` (the shape of
    ``[module.X.json] from_json_why``, gh-1706), so the call gains *why*, a
    ``const char **`` expression -- ``&_why`` where the site owns the
    local, or a parameter it was handed. Without, the one-argument call is
    what gh-1711 emitted. The Python faces (constructor keyword and setter,
    through ``_attach_<name>``), the generic JSON record and the c-face
    CLI's ``--<name>`` all call it through here, so no face can pass the
    reason while another drops it.

    >>> p = OwnedPtr("f", "T *", "", "", "", "", "c", "d", "tp", "tf")
    >>> _owned_ptr_parse_call(p, "s", "&_why")
    'tp(s)'
    >>> _owned_ptr_parse_call(p._replace(parse_why=True), "s", "&_why")
    'tp(s, &_why)'
    """
    tail = f", {why}" if p.parse_why else ""
    return f"{p.parse_fn}({text}{tail})"


def _owned_ptrs(cfg: dict, module: str) -> "list[tuple[str, OwnedPtr]]":
    """``(field name, resolved)`` for each owned-pointer source field."""
    return [
        (f["name"], owned_ptr(cfg, f))
        for f in C.composer_source(cfg, module).get("fields", [])
        if _field_is_owned_ptr(f)
    ]


class _Seam(NamedTuple):
    """One straight-C seam the bridge header declares (gh-998), before
    :func:`_seams` merges the entries that name one function (gh-1739).

    ``prototype`` is the declaration line itself -- what two entries naming
    one ``name`` must agree on, since C declares a function once.
    ``owner`` says which manifest key named it, for the refusal when they
    do not; ``comment`` is the text above the prototype.
    """

    name: str
    prototype: str
    owner: str
    comment: str


def _owned_ptr_prototypes(cfg: dict, module: str) -> "list[_Seam]":
    """The four host functions of every owned-pointer field, as
    :class:`_Seam` entries: one per field and function, so a name two fields
    share appears once for each of them, and :func:`_seams` both declares it
    once and refuses the pair when their prototypes disagree (gh-1739).

    The signatures are the design's contract (gh-1711), so jm writes them
    down once, in the bridge header, and a host function declared any other
    way is a compile error naming it rather than a call through the wrong
    type. ``T`` is the pointee: the source may hold a ``const T *``, but the
    functions take and return the owned, mutable ``T *``.
    """
    out: "list[_Seam]" = []
    for name, p in _owned_ptrs(cfg, module):
        t = p.ctype[:-1].rstrip()
        for key, fn, proto, what in (
            ("copy_fn", p.copy_fn, f"{t} *{p.copy_fn}(const {t} *);", "copy"),
            ("free_fn", p.free_fn, f"void {p.free_fn}({t} *);", "free"),
            (
                "parse_fn",
                p.parse_fn,
                f"{t} *{p.parse_fn}(const char *"
                + (f", {WHY_C_PARAM}" if p.parse_why else "")
                + ");",
                # gh-1735: the sentence a refusal leaves in *why is raised.
                "parse, naming a refusal in *why" if p.parse_why else "parse",
            ),
            (
                "format_fn",
                p.format_fn,
                f"char *{p.format_fn}(const {t} *);",
                "format",
            ),
        ):
            out.append(
                _Seam(
                    fn,
                    proto,
                    f"source field `{name}` ({key})",
                    f"/* Owned pointer `{name}` (gh-1711): {what}. */",
                )
            )
    return out


def _replace_c(
    tname: str,
    obj: str,
    struct: str,
    name: str,
    members: "list[tuple[str, str]]",
    attach: str,
    free: str,
    gen_destroy: str,
    check: str = "",
) -> str:
    """``<tname>_replace_<name>``: swap one owned buffer on a live source.

    gh-2274. A source's ``bytes`` / complex-stream / owned-pointer field is a
    heap buffer the source owns, and a generator built from the source
    (``generates``, run with the GIL released by ``steps()``) may borrow it.
    The ``_attach_*`` functions free the old buffer and install the new one,
    and the setters called them on ``self->src`` directly: a setter on thread
    B freed a buffer thread A's generator was reading, and left the
    generator, built from the OLD config, in place.

    This is the one place the property setter replaces a field
    (``__init__`` converts every field into a copy of its own and commits
    it whole, gh-2864):

    1. the new value is converted into a COPY of the source struct whose
       member is cleared -- converting can run Python (``__array__``,
       ``__index__``), which may run any other thread, so it touches nothing
       a generator can see (and a refused value leaves the field as it was);
    2. with the GIL held and nothing yielding from here on, wait for the
       running ``steps()`` (`_inflight.wait`) and drop the generator, so the
       next ``steps()`` rebuilds it from the new config, as a re-``__init__``
       does;
    3. then free the old buffer and install the new one -- pure C.

    Parameters
    ----------
    members : list of (member, zero)
        The struct members the field lives in (``c_ptr`` / ``c_len`` may name
        a nested path), each with the value that means "empty".
    attach : str
        The call converting ``value`` into ``_jm_copy``, as an expression.
    free : str
        The statement freeing a buffer, with ``{src}`` for the struct it is
        read from.
    gen_destroy : str
        The generator's destroy function when the source declares
        ``generates``; ``""`` otherwise, when there is nothing to wait for
        and no generator to drop.
    check : str, optional
        gh-2856: :func:`check_c`'s block against ``&_jm_copy``, whose failure
        frees the converted buffer and returns 0, so the copy is checked
        whole before anything is installed.

    Examples
    --------
    >>> print(_replace_c("S", "SObject", "s_t", "bits",
    ...     [("bits", "NULL"), ("n_bits", "0")],
    ...     "_attach_bytes(&_jm_copy.bits, &_jm_copy.n_bits, value)",
    ...     "free({src}.bits);", ""), end="")
    static int
    S_replace_bits(SObject *self, PyObject *value)
    {
        s_t _jm_copy = self->src;
        _jm_copy.bits = NULL;
        _jm_copy.n_bits = 0;
        if (!_attach_bytes(&_jm_copy.bits, &_jm_copy.n_bits, value))
            return 0;
        free(self->src.bits);
        self->src.bits = _jm_copy.bits;
        self->src.n_bits = _jm_copy.n_bits;
        return 1;
    }
    """
    clear = "".join(f"    _jm_copy.{m} = {z};\n" for m, z in members)
    commit = ""
    if gen_destroy:
        commit = _inflight.wait(
            "self",
            free.format(src="_jm_copy") + " return 0;",
            "    ",
        ) + _gen_drop_c(gen_destroy)
    install = "".join(
        f"    self->src.{m} = _jm_copy.{m};\n" for m, _ in members
    )
    return (
        f"static int\n{tname}_replace_{name}({obj} *self, PyObject *value)\n"
        f"{{\n    {struct} _jm_copy = self->src;\n{clear}"
        f"    if (!{attach})\n        return 0;\n"
        f"{check}{commit}    {free.format(src='self->src')}\n{install}"
        "    return 1;\n}\n"
    )


def _owned_ptr_attach_c(cfg: dict, struct: str, f: dict) -> str:
    """``_attach_<name>``: bind one owned-pointer field from a Python value.

    ``None`` clears it; a ``str`` goes through ``parse_fn``; anything else is
    unwrapped by the shared capsule emitter and copied through ``copy_fn``,
    because a capsule LENDS its pointer. The old value is freed only once the
    new one exists, so a refused assignment leaves the source as it was.
    """
    p = owned_ptr(cfg, f)
    n = f["name"]
    # gh-1735: under `parse_why` the host's sentence is raised, through the
    # one emitter every reason-carrying refusal shares; this text stays the
    # raise when the reader gives none.
    fallback = (
        "PyErr_SetString(PyExc_ValueError,\n"
        f'                "{n}: {p.parse_fn} refused the text");\n'
    )
    why = WHY_LOCAL if p.parse_why else ""
    call = _owned_ptr_parse_call(p, "_jm_s", WHY_C_ARG)
    parse = (
        (f"        {WHY_DECL}\n" if why else "")
        + f"        _jm_new = {call};\n"
        + "        if (!_jm_new) {\n"
        + reason_raise_c(fallback, why, indent=12)
        + "            return 0;\n"
        "        }"
    )
    if p.capsule:
        other = (
            capsule_unwrap_c(
                n,
                p.ctype,
                p.capsule,
                "_jm_obj",
                "return 0;",
                indent="        ",
            )
            + f"""
        _jm_new = {p.copy_fn}({n});
        if (!_jm_new) {{
            PyErr_SetString(PyExc_RuntimeError,
                            "{p.copy_fn} returned NULL");
            return 0;
        }}"""
        )
    else:
        other = f"""        PyErr_Format(PyExc_TypeError,
                     "{n} must be str or None, not %s",
                     Py_TYPE(_jm_obj)->tp_name);
        return 0;"""
    return f"""/* gh-1711: bind `{n}` -- None clears it, a str goes through
 * {p.parse_fn}, anything else is copied. The source owns the result. */
static int
_attach_{n}({struct} *_jm_src, PyObject *_jm_obj)
{{
    {p.ctype}_jm_new = NULL;
    if (!_jm_obj || _jm_obj == Py_None) {{
        /* cleared */
    }} else if (PyUnicode_Check(_jm_obj)) {{
        Py_ssize_t _jm_len;
        const char *_jm_s = PyUnicode_AsUTF8AndSize(_jm_obj, &_jm_len);
        if (!_jm_s)
            return 0;
        /* The whole str or nothing: a NUL would hand the parser a prefix
         * (the same refusal as a coerce_str_fn field, gh-1709). */
        if (strlen(_jm_s) != (size_t)_jm_len) {{
            PyErr_SetString(PyExc_ValueError, "embedded null character");
            return 0;
        }}
{parse}
    }} else {{
{other}
    }}
    {p.free_fn}(({p.ctype})_jm_src->{p.member});
    _jm_src->{p.member} = _jm_new;
    return 1;
}}
"""


def _field_is_enum(field: dict) -> bool:
    return bool(field.get("enum"))


def _row(module: str, table: str, name: str) -> str:
    """How a refusal names one composer row.

    >>> _row("mix", "settings", "gain")
    "composer module 'mix' settings row 'gain'"
    """
    return f"composer module '{module}' {table} row '{name}'"


def _number_meta(ctype: str, where: str) -> dict:
    """The ``_CTYPE_META`` row of a composer row that crosses as one number.

    gh-2035: a composer's settings, segment fields, computed properties and
    source fields converted their value without reading its declared type --
    every setting through ``PyLong_AsLong`` / ``PyLong_FromLong``, the rest
    through two private helpers that knew five types and sent every other one
    through ``long``. So a ``double`` setting read back truncated, a ``bool``
    read back as an ``int`` and a complex lost its imaginary part, all
    without an error. Every one of those faces now converts by this row, the
    one each object face converts by: ``to_py`` out, and
    :func:`~just_makeit._context._parse.scalar_parse_c` /
    :func:`~just_makeit._context._parse.scalar_arg_c` in.

    The lookup is :func:`~just_makeit._capsule.scalar_meta`, so an array or a
    spelling jm does not know is refused, naming the row (gh-2009), before
    anything is written. A string is refused too: these rows hold a number,
    and a ``const char *`` a segment kept would point into a Python object
    that does not outlive the call.

    Raises
    ------
    Refusal
        When *ctype* is not a number jm converts.

    Examples
    --------
    >>> _number_meta("double", "x")["fmt"]
    'd'
    >>> try:
    ...     _number_meta("const char *", "composer module 'm' settings row 's'")
    ... except Refusal as e:
    ...     print(e)
    composer module 'm' settings row 's': `type = "const char *"` is a string, and this row crosses as one number: a numeric C scalar.
    """
    meta = scalar_meta(ctype, where)
    if meta["kind"] == "str":
        raise Refusal(
            f'{where}: `type = "{ctype}"` is a string, and this row crosses '
            f"as one number: a numeric C scalar."
        )
    return meta


def _one_real_number(f: dict, module: str, face: str) -> None:
    """Refuse a segment field *face* would carry as one real number.

    gh-2035: the JSON face writes every segment field as a ``double``
    (``cJSON_AddNumberToObject``) and the CLI face reads one with
    ``strtod`` / ``strtoull``; a complex field compiled through both and
    lost its imaginary part on every round trip. The Python face converts a
    complex now, so the field is refused only where it would be truncated.
    """
    where = _row(module, "segment.fields", f["name"])
    if _number_meta(f["type"], where)["kind"] == "complex":
        raise Refusal(
            f'{where}: `type = "{f["type"]}"` is complex, and the {face} '
            f"carries a segment field as one real number, so its imaginary "
            f"part would be dropped. Declare the real and imaginary parts as "
            f"two fields."
        )


# ── enum SSOT → C tables ─────────────────────────────────────────────────────


def _decoded_enums(cfg: dict, module: str) -> list[str]:
    """The enums whose C int the extension turns back into a choice string.

    gh-1748. Every source and segment field that `_field_is_enum` answers
    gets a getter emitting `_enumc.decode_c` (and a ``to_json`` entry
    through `_enumc.name_expr`), and every setting with an ``enum`` a getter
    decoding it. A serializer parameter is only ever looked up. This is the
    set `render_enum_tables` gives a constant-bound enum's ``_name``
    reverse lookup for, so a composer whose only reference to such an enum
    is a serializer parameter does not carry a function nothing calls.
    """
    seen: list[str] = []
    for tbl in (
        C.composer_source(cfg, module),
        C.composer_segment(cfg, module),
    ):
        for f in tbl.get("fields", []):
            e = f.get("enum") if _field_is_enum(f) else ""
            if e and e not in seen:
                seen.append(e)
    # gh-1126: a string-valued setting resolves through the same tables, and
    # without this the emitted C referenced `_enum_<cname>_<name>` that
    # nothing declared -- a compile error in the user's project. Found by
    # rendering and grepping for the table, not by reading this function.
    for st in C.composer_settings(cfg, module):
        e = st.get("enum")
        if e and e not in seen:
            seen.append(e)
    return seen


def _enums_used(cfg: dict, module: str) -> list[str]:
    """Ordered, de-duplicated enum names referenced by the source/segment
    fields of *module* (so we only emit the tables the type actually needs)."""
    seen = _decoded_enums(cfg, module)
    # gh-317: delegated serializers' enum params need their SSOT tables too.
    for s in C.composer_serializers(cfg, module):
        for p in s.get("params", []):
            e = p.get("enum")
            if e and e not in seen:
                seen.append(e)
    return seen


def _drop_uncalled(
    text: str, definition: str, fn: str, replacement: str = ""
) -> str:
    r"""*text* without *definition* when nothing else in it calls *fn*.

    gh-1863. A composer translation unit carries a few ``static`` helpers
    that only some shapes call -- the enum lookup, ``_attach_bytes`` -- and
    an uncalled ``static`` function is ``-Wunused-function``, an error under
    ``-Werror``. Whether a shape calls one is decided by eight emit sites
    under different conditions, so a predicate restating them would be a
    second copy of those conditions, drifting the first time a ninth is
    added. Instead the finished text is asked, which cannot disagree with
    what it contains: the helper stays exactly when ``fn(`` appears outside
    its own definition.

    A hand-written ``*_ext_extra.c`` is ``#include``d into the same unit
    but is not in *text*, so it cannot keep a helper alive. That is the
    rule the module and handle faces already follow for the lookup (gh-1745):
    these helpers are jm's private glue, not API an extra may rely on.

    Parameters
    ----------
    text : str
        The rendered translation unit (or the part of it holding both the
        definition and every possible caller).
    definition : str
        The helper's rendered definition, exactly as it occurs in *text*.
        It must occur exactly once: zero means the caller passed a stale
        rendering, and two would make "elsewhere" ambiguous.
    fn : str
        The helper's name; a call is ``fn(`` anywhere outside *definition*.
    replacement : str, optional
        What stands in for a dropped definition (the enum tables keep their
        tables and drop only the lookup). A dropped definition with no
        replacement takes its trailing blank line with it.

    Returns
    -------
    str

    Examples
    --------
    >>> d = "static int f(void) { return 0; }\n"
    >>> _drop_uncalled("a\n" + d + "\nb\n", d, "f")
    'a\nb\n'
    >>> called = "a\n" + d + "int x = f();\n"
    >>> _drop_uncalled(called, d, "f") == called
    True
    """
    if not fn.isidentifier():
        # A snippet passed as the name is never found followed by "(", so
        # every helper would be dropped, called or not -- measured, when the
        # lookup's source text was passed here instead of its name.
        raise AssertionError(f"_drop_uncalled: {fn[:40]!r} is not a name")
    if text.count(definition) != 1:
        raise AssertionError(
            f"_drop_uncalled: {fn}'s definition occurs "
            f"{text.count(definition)} times, expected exactly once"
        )
    if f"{fn}(" in text.replace(definition, ""):
        return text
    if not replacement and definition + "\n" in text:
        definition += "\n"
    return text.replace(definition, replacement)


def render_enum_tables(
    cfg: dict,
    module: str,
    *,
    decoded: "list[str] | None" = None,
    looked_up: "list[str] | None" = None,
) -> str:
    """The lookup plus one table per enum this module references.

    Order **is** the C int (the ``[[enum]]`` SSOT contract — append-only), so
    every face agrees about what a choice means. The emitter is shared with
    every other face (gh-1026); only the SET of enums differs, and that is
    what `_enums_used` decides.

    *decoded* is the set a translation unit decodes (gh-1748); ``None`` is
    the extension's, :func:`_decoded_enums`. The generated CLI only
    validates flags, so it passes an empty list.

    *looked_up* is `_enumc.render_tables`'s (gh-1745); a caller passes
    ``[]`` for the lookup-free rendering :func:`_drop_lookup_if_uncalled`
    swaps in.
    """
    return _enumc.render_tables(
        _enums_used(cfg, module),
        C.enums(cfg),
        decoded=_decoded_enums(cfg, module) if decoded is None else decoded,
        looked_up=looked_up,
    )


def _drop_lookup_if_uncalled(
    text: str, cfg: dict, module: str, *, decoded: "list[str] | None" = None
) -> str:
    """*text* with the enum lookup removed when nothing in it calls it.

    gh-1863: *text* holds :func:`render_enum_tables` rendered with the same
    *decoded*; the tables stay either way, only the lookup goes.
    """
    return _drop_uncalled(
        text,
        render_enum_tables(cfg, module, decoded=decoded),
        # The NAME, from the one place that spells it.
        _enumc.symbols("", "")[0],
        render_enum_tables(cfg, module, decoded=decoded, looked_up=[]),
    )


# ── source type (e.g. Synth) ─────────────────────────────────────────────────


def _ranged_map(table: dict) -> dict[str, str]:
    """``{field_name: WFM_RANGE_* flag macro}`` for a composer source/segment
    ``ranged`` table. A ranged field accepts a ``(lo, hi)`` pair in addition to
    a scalar; the composer redraws it uniformly each repeat. Declared as
    ``ranged = [{name = "freq", flag = "WFM_RANGE_FREQ"}, …]`` — the backing
    struct must carry a ``<name>_hi`` companion and a ``ranged`` flag field."""
    return {r["name"]: r["flag"] for r in table.get("ranged", [])}


def _annotate_ranged(fields: list[dict], rmap: dict[str, str]) -> list[dict]:
    """Tag each field dict with ``_ranged`` (its flag macro) when rangeable."""
    return [
        {**f, "_ranged": rmap[f["name"]]} if f["name"] in rmap else f
        for f in fields
    ]


def _has_ranged(cfg: dict, module: str) -> bool:
    """True when any source or segment field is rangeable (so the shared
    ``_jm_parse_range`` helper is emitted)."""
    return bool(
        _ranged_map(C.composer_source(cfg, module))
        or _ranged_map(C.composer_segment(cfg, module))
    )


def reference_errors(cfg: dict, module: str) -> "list[str]":
    """Every name in a composer's tables that refers to nothing (gh-1914).

    * a ``ranged`` row on ``source`` / ``segment`` whose ``name`` is not one
      of that table's ``fields``: `_annotate_ranged` tags the fields it
      finds, so the row did nothing;
    * ``[module.X.oo] discriminant`` naming no source field (or alias of
      one): each factory passed a keyword the source type does not take;
    * a factory name its discriminant cannot take: not one of the field's
      ``[[enum]]`` values, or a field that reads no ``str`` at all. Each
      such factory raised on every call. A field whose ``str`` the
      project's own function reads (an owned pointer, ``coerce_str_fn``)
      is left to that function.

    Called from `_config.reference_errors`, which `load` runs. An enum the
    discriminant names but nobody declares is that function's to report.

    >>> cfg = {"module": {"m": {"kind": "composer",
    ...     "source": {"fields": [{"name": "f", "enum": "e"}],
    ...                "ranged": [{"name": "g", "flag": "R"}]}}},
    ...     "enum": [{"name": "e", "values": ["a"]}]}
    >>> print(reference_errors(cfg, "m")[0])
    [module.m.source] ranged: 'g' is not one of its fields. Fields: f.
    >>> cfg["module"]["m"]["source"]["ranged"] = []
    >>> cfg["module"]["m"]["oo"] = {"discriminant": "f", "factories": ["b"]}
    >>> print(reference_errors(cfg, "m")[0])
    ... # doctest: +NORMALIZE_WHITESPACE
    [module.m.oo] factory 'b' is not a value of [[enum]] 'e', which the
    discriminant 'f' takes. Values: a.
    """
    errors: "list[str]" = []
    source = C.composer_source(cfg, module)
    for key, table in (
        ("source", source),
        ("segment", C.composer_segment(cfg, module)),
    ):
        names = [str(f.get("name")) for f in table.get("fields") or []]
        for row in table.get("ranged") or []:
            if row.get("name") not in names:
                errors.append(
                    f"[module.{module}.{key}] ranged: '{row.get('name')}' is "
                    f"not one of its fields. Fields: "
                    f"{', '.join(names) or '(none)'}."
                )
    oo = C.composer_oo(cfg, module)
    disc = oo.get("discriminant")
    if not disc:
        return errors
    by_name = {
        name: f
        for f in source.get("fields") or []
        for name in [f.get("name"), *(f.get("aliases") or [])]
    }
    field = by_name.get(disc) if isinstance(disc, str) else None
    if field is None:
        errors.append(
            f'[module.{module}.oo] `discriminant = "{disc}"` names no source '
            f"field. Fields: {', '.join(map(str, by_name)) or '(none)'}."
        )
        return errors
    factories = [f for f in oo.get("factories") or [] if isinstance(f, str)]
    enum = field.get("enum")
    if enum:
        values = C.enums(cfg).get(enum)
        errors += [
            f"[module.{module}.oo] factory '{fac}' is not a value of "
            f"[[enum]] '{enum}', which the discriminant '{disc}' takes. "
            f"Values: {', '.join(values)}."
            for fac in factories
            if values is not None and fac not in values
        ]
    elif factories and not (
        _field_is_owned_ptr(field) or coerce_str_fn(field)
    ):
        errors.append(
            f"[module.{module}.oo] factories set the discriminant '{disc}' "
            "to their own name, and that source field has no `enum`, so it "
            "takes no name. Give it an `enum`, or drop factories."
        )
    return errors


# Shared scalar-or-(lo, hi) splitter for ranged composer fields. It returns
# the bound OBJECTS, never their values: each converts at the call site by
# its field's own type row (`_range_parse_c`). -1 is an error; 0 a scalar,
# in *lo; 1 a 2-sequence (not str/bytes), in *lo and *hi. Every bound it
# hands back is a new reference. Reproducible draws happen in the composer
# core -- this only records the bounds the user passed.
_RANGE_PARSE_FN = "\n".join(
    [
        "static int",
        "_jm_parse_range(PyObject *o, PyObject **lo, PyObject **hi)",
        "{",
        "    if (PySequence_Check(o) && !PyUnicode_Check(o)",
        "        && !PyBytes_Check(o)) {",
        "        if (PySequence_Size(o) != 2) {",
        "            PyErr_SetString(PyExc_ValueError,",
        '                            "range must be a (low, high) pair");',
        "            return -1;",
        "        }",
        "        *lo = PySequence_GetItem(o, 0);",
        "        *hi = *lo ? PySequence_GetItem(o, 1) : NULL;",
        "        if (!*hi) {",
        "            Py_XDECREF(*lo);",
        "            return -1;",
        "        }",
        "        return 1;",
        "    }",
        "    Py_INCREF(o);",
        "    *lo = o;",
        "    *hi = NULL;",
        "    return 0;",
        "}",
        "",
    ]
)


def render_range_helper(cfg: dict, module: str) -> str:
    """Emit the shared ranged-field parser once, when the module uses ranges."""
    return _RANGE_PARSE_FN if _has_ranged(cfg, module) else ""


def _range_parse_c(
    f: dict,
    meta: dict,
    src: str,
    dst: str,
    mask: str,
    fail: str,
    indent: str = "    ",
) -> str:
    """Statements storing ranged field *f* from the ``PyObject *`` *src*.

    gh-2224: each bound converts by the field's own ``_CTYPE_META`` row,
    through :func:`~just_makeit._context._parse.scalar_parse_c` -- the parse
    a plain field of that type takes, so an integer keeps every bit and one
    its type cannot hold is refused (gh-2144). This read both bounds as
    doubles and cast them, so a 64-bit value past 2**53 changed and an
    ``int8_t`` given 300 wrapped. Nothing is stored until both bounds have
    converted, so a refused pair leaves the field as it was.

    Parameters
    ----------
    f : dict
        The field row, annotated ``_ranged`` with its flag macro.
    meta : dict
        Its ``_CTYPE_META`` row (:func:`_number_meta`).
    src : str
        The C expression naming the value: a scalar or a ``(lo, hi)`` pair.
    dst : str
        The field's lvalue; its companion is ``<dst>_hi``.
    mask : str
        The ``ranged`` bitmask lvalue the field's flag is set in.
    fail : str
        The C statement leaving the wrapper once an exception is set.
    indent : str, optional
        Prefixed to every line. The statements declare locals, so the
        caller puts them in a block of their own.

    Returns
    -------
    str
        The statements, each line ending in a newline.
    """
    n, flag, i = f["name"], f["_ranged"], indent
    j = i + "    "
    lo = scalar_parse_c(
        f["type"],
        "_a",
        "_lo",
        f"{{ Py_DECREF(_a); Py_XDECREF(_b); {fail} }}",
        label=n,
        meta=meta,
        indent=i,
    )
    hi = scalar_parse_c(
        f["type"],
        "_b",
        "_hi",
        f"{{ Py_DECREF(_b); {fail} }}",
        label=n,
        meta=meta,
        indent=j,
    )
    return (
        f"{i}PyObject *_a = NULL, *_b = NULL;\n"
        f"{i}int _r = _jm_parse_range({src}, &_a, &_b);\n"
        f"{i}if (_r < 0)\n"
        f"{i}    {fail}\n"
        f"{lo}"
        f"{i}Py_DECREF(_a);\n"
        f"{i}if (_r) {{\n"
        f"{hi}"
        f"{j}Py_DECREF(_b);\n"
        f"{j}{dst}_hi = _hi;\n"
        f"{j}{mask} |= {flag};\n"
        f"{i}}} else {{\n"
        f"{j}{mask} &= ~(unsigned){flag};\n"
        f"{i}}}\n"
        f"{i}{dst} = _lo;\n"
    )


def _range_return_c(meta: dict, dst: str, indent: str = "        ") -> str:
    """The statement returning ranged field *dst* as its ``(lo, hi)`` tuple.

    gh-2224: each bound by its type's own ``to_py``. ``"(dd)"`` on a source
    and ``"(nn)"`` on a segment changed a 64-bit value past 2**53, read an
    integer source pair back as floats and truncated a ``double`` segment
    pair. ``N`` hands the new references to the tuple, which releases them
    if either conversion failed.

    >>> from just_makeit._types import _CTYPE_META
    >>> print(_range_return_c(_CTYPE_META["int64_t"], "s->f", ""))
    return Py_BuildValue("(NN)",
                         PyLong_FromLongLong((long long)s->f),
                         PyLong_FromLongLong((long long)s->f_hi));
    """
    cont = indent + " " * len("return Py_BuildValue(")
    return (
        f'{indent}return Py_BuildValue("(NN)",\n'
        f"{cont}{meta['to_py'](dst)},\n"
        f"{cont}{meta['to_py'](dst + '_hi')});"
    )


#: gh-1525: what the source type's ``tp_init`` declares beside the source
#: fields, each of which becomes a C local of the same name: the sample rate
#: every source takes as a trailing keyword.
SOURCE_INIT_LOCALS = frozenset({"fs"})

#: gh-2678: the source type's ``fs`` when nothing declares one -- the value
#: every source took before the declaration was read, kept so a project
#: whose generator has no ``fs`` init param builds as it did.
_SOURCE_FS_FALLBACK = {
    "name": "fs",
    "type": "double",
    "default": "1e6",
    "doc": "Sample rate in Hz, handed to the generator the source builds.",
}


def source_fs(cfg: dict, module: str) -> dict:
    """The source type's trailing ``fs`` argument, as one field row.

    gh-2678. Every other argument of the source type's constructor is a
    ``[[module.X.source.fields]]`` row, and its runtime default, its
    ``.pyi`` docstring entry and its getset doc all render from that row.
    ``fs`` had no row: the constructor's default was ``1e6`` written here,
    while the class docstring borrowed the SEGMENT's ``fs`` field -- so
    doppler's ``Synth`` documented ``default 1.0`` and ran at 1e6, and a
    caller passing ``freq`` in cycles per sample got an offset a million
    times too small.

    The row is the composed object's own declaration: the ``fs`` init param
    of the source's ``object`` (else ``generates.generator``), whose
    constructor the value is ultimately handed to through ``bridge_fn``.
    Its ``default`` and ``doc`` are the source's. With no such param the
    row is :data:`_SOURCE_FS_FALLBACK`, documented as what it is. The
    segment's ``fs`` field documents the segment only.

    Every face reads this one row: the ``tp_init`` default
    (:func:`render_source_type`), the getset doc and the class docstring
    (:func:`type_doc_lines`).

    gh-2747: the init param's ``default_raw`` (a C expression, typically
    a header constant) is its default, as it is for any other init param:
    the row's ``default`` is :func:`~just_makeit._types.parse_seed`'s
    reading of ``default`` beside ``default_raw``, so the ``tp_init``
    local is seeded with the constant and the docstring names it, as it
    names a numeric field's constant. Before this a raw default read as no
    default and was refused, so a project kept the literal in the
    manifest beside the constant in C.

    gh-2747: ``[module.X.source] fs_get_fn = "<fn>"`` is the row's
    :func:`get_fn`, so ``Synth.fs`` reads through the project's resolver
    exactly as a source field does (gh-2710)::

        double fn(const <source struct> *, double fs);

    handed the stored ``fs``. Only the Python read changes; the setter,
    the constructor, the stored member (what ``bridge_fn`` is handed) and
    the record keep the stored value.

    Raises
    ------
    Refusal
        If the object declares ``fs`` with neither ``default`` nor
        ``default_raw``: the source's argument is optional, and a value jm
        made up beside a declaration that has none is the split this
        function exists to remove.

    Examples
    --------
    >>> cfg = {
    ...     "module": {"m": {"source": {"object": "g"}}},
    ...     "g": {"init_params": [
    ...         {"name": "fs", "type": "double", "default": "48000.0",
    ...          "doc": "Rate."}]},
    ... }
    >>> r = source_fs(cfg, "m")
    >>> r["default"], r["doc"]
    ('48000.0', 'Rate.')
    >>> source_fs({"module": {"m": {"source": {}}}}, "m")["default"]
    '1e6'
    >>> cfg["g"]["init_params"][0] = {"name": "fs", "type": "double",
    ...                               "default_raw": "G_FS"}
    >>> cfg["module"]["m"]["source"]["fs_get_fn"] = "g_fs"
    >>> r = source_fs(cfg, "m")
    >>> r["default"], r["get_fn"]
    ('G_FS', 'g_fs')
    """
    src = C.composer_source(cfg, module)
    row = _source_fs_row(cfg, module, src)
    fn = src.get("fs_get_fn")
    if fn:
        row["get_fn"] = fn
    return row


def _source_fs_row(cfg: dict, module: str, src: dict) -> dict:
    """:func:`source_fs`'s row before its ``fs_get_fn``: the declaration."""
    obj = src.get("object") or (src.get("generates") or {}).get("generator")
    if not obj:
        return dict(_SOURCE_FS_FALLBACK)
    for p in C.init_params(cfg, obj):
        if p[0] != "fs":
            continue
        if not (p[2] or p[3]):
            raise Refusal(
                f"composer module '{module}': the source type's `fs` takes "
                f"its default from [[{obj}.init_params]] `fs`, which has "
                "none. Give that init param a `default` or a `default_raw` "
                "(gh-2678, gh-2747)."
            )
        return {
            "name": "fs",
            "type": "double",
            "default": T.parse_seed("double", p[2], p[3]),
            "doc": p[9] if len(p) > 9 and p[9] else _SOURCE_FS_FALLBACK["doc"],
        }
    return dict(_SOURCE_FS_FALLBACK)


#: gh-1525: what a delegated serializer (:func:`render_serializers`) declares
#: beside its params: the resolved segment array it hands the C serializer.
SERIALIZER_LOCALS = frozenset({"segs"})


def arg_scopes(
    cfg: dict, module: str
) -> "list[tuple[str, str, list, frozenset[str]]]":
    """Every generated wrapper whose C locals a manifest name becomes.

    ``(owner, C function, params, declares)``: the source type's
    ``tp_init``, whose locals are the source fields, and each delegated
    serializer, whose locals are its params. The arguments
    :func:`~just_makeit._builtins.require_param_names` takes, plus the
    function they describe, so ``tests/test_gh1525_kind_arg_local_names.py``
    can hold *declares* to the rendered C. Every other wrapper here reads
    its values out of a ``kwargs`` dict or a struct, so a manifest name
    never becomes one of its locals.
    """
    src = C.composer_source(cfg, module)
    cname = C.composer_oo(cfg, module).get("composer_type_name", "Composer")
    scopes = [
        (
            f"composer module '{module}' source field",
            f"{src['type_name']}_init",
            list(src.get("fields", [])),
            SOURCE_INIT_LOCALS
            | _raw_locals(
                f for f in _source_fields(cfg, module) if _is_plain_scalar(f)
            ),
        )
    ]
    for s in C.composer_serializers(cfg, module):
        params = list(s.get("params", []))
        scopes.append(
            (
                f"composer module '{module}' serializer '{s['name']}'",
                f"{cname}_{s['name']}",
                params,
                SERIALIZER_LOCALS
                | _raw_locals(p for p in params if not p.get("enum")),
            )
        )
    return scopes


def _is_plain_scalar(f: dict) -> bool:
    """A source field that crosses as one C scalar: none of the shapes
    (enum string, bytes / complex buffer, ranged pair, owned pointer) that
    parse a Python object of their own."""
    return not (
        _field_is_enum(f)
        or _field_is_buffer(f)
        or f.get("_ranged")
        or _field_is_owned_ptr(f)
    )


def _raw_locals(rows) -> "frozenset[str]":
    """The ``<name>_raw`` locals :func:`scalar_arg_c` declares for the
    manifest *rows* (`scalar_raw_locals`, gh-2035)."""
    return scalar_raw_locals((r["name"], r.get("type", "")) for r in rows)


def _source_fields(cfg: dict, module: str) -> list[dict]:
    tbl = C.composer_source(cfg, module)
    fields = _annotate_ranged(list(tbl.get("fields", [])), _ranged_map(tbl))
    return [_annotate_owned_ptr(cfg, f) for f in fields]


def _annotate_owned_ptr(cfg: dict, f: dict) -> dict:
    """Tag an owned-pointer field with what its ``.pyi`` accepts (gh-1711).

    ``_py_accepts`` is the constructor / setter annotation: the referenced
    class for an ``object``, ``object`` for a bare capsule (a capsule has no
    nameable type before 3.13), then ``str | None`` always. ``_py_import`` is
    the import the class needs, empty otherwise.
    """
    if not _field_is_owned_ptr(f):
        return f
    op = owned_ptr(cfg, f)
    head = op.py_class or ("object" if op.capsule else "")
    return {
        **f,
        "_py_accepts": f"{head} | str | None" if head else "str | None",
        "_py_import": op.py_import,
    }


def _source_generates(cfg: dict, module: str) -> dict | None:
    """The source's standalone-generation config, with generic defaults filled.

    ``[module.X.source.generates]`` opts the source type into standalone sample
    generation by delegating to a *composed generator* object. Keys:

    ``generator``    the composed generator object name (e.g. ``"wfm_synth"``);
    ``bridge_fn``    a straight-C function ``<state_type> *fn(const <struct> *,
                     double fs)`` the project writes (its construction algorithm —
                     no CPython); jm emits the binding that calls it.
    ``bridge_error_fn``  optional (gh-1307): ``const char *fn(const <struct> *,
                     double fs)``, consulted only when ``bridge_fn`` returns
                     NULL. A non-NULL string is the reason, raised as
                     ``ValueError``; NULL keeps ``RuntimeError("<bridge_fn>
                     returned NULL")``. It takes ``bridge_fn``'s own arguments,
                     because "why did this call refuse" is a question about the
                     same inputs -- a sample rate too low for the config is a
                     reason too.

    ``methods``      optional (gh-2259): names of the generator's declared
                     methods the source exposes too, each bound against the
                     generator ``steps`` builds (:func:`_source_delegated`).
                     Only the names listed: nothing is inherited implicitly.

    Defaults (overridable): ``state_type = <generator>_state_t``,
    ``steps_fn/step_fn/reset_fn/destroy_fn = <generator>_{steps,step,reset,
    destroy}``, ``header = <generator>/<generator>_core.h``,
    ``output_type = "float _Complex"`` (NumPy ``complex64``). Returns ``None`` when
    the source declares no generation."""
    g = C.composer_source(cfg, module).get("generates")
    if not g:
        return None
    gen = g["generator"]
    # gh-1591: the defaults are the generator's DERIVED symbols, so they
    # come from its stem; a declared name is the author's and stays as is.
    sym = CSYM.stem(cfg, gen)
    return {
        "generator": gen,
        "bridge_fn": g["bridge_fn"],
        "bridge_error_fn": g.get("bridge_error_fn", ""),
        "state_type": g.get("state_type", f"{sym}_state_t"),
        "steps_fn": g.get("steps_fn", f"{sym}_steps"),
        "step_fn": g.get("step_fn", f"{sym}_step"),
        "reset_fn": g.get("reset_fn", f"{sym}_reset"),
        "destroy_fn": g.get("destroy_fn", f"{sym}_destroy"),
        "header": g.get("header", INC.core_include(gen, cfg)),
        "output_type": g.get("output_type", "float _Complex"),
        "methods": list(g.get("methods") or []),
    }


def _bridge_refused(gen: dict) -> "list[tuple[str, str]]":
    """What a call that builds the generator raises when ``bridge_fn`` refuses.

    The ``Raises`` entries of every source member that builds the generator
    on its first call: ``steps`` and ``step`` (gh-1356), and each method the
    source delegates (gh-2259), whose own entries these join. They follow
    the generated C exactly: with ``bridge_error_fn`` declared (gh-1307) a
    refusal with a reason is ``ValueError`` carrying it and one without is
    ``RuntimeError``; without it every refusal is ``RuntimeError``.

    >>> [e for e, _ in _bridge_refused({"bridge_fn": "b"})]
    ['RuntimeError']
    >>> for e, why in _bridge_refused({"bridge_fn": "b", "bridge_error_fn": 1}):
    ...     print(e, "--", why)
    ValueError -- If `b` refuses this configuration; the message is its reason.
    RuntimeError -- If `b` fails and gives no reason.
    """
    if gen.get("bridge_error_fn"):
        return [
            (
                "ValueError",
                f"If `{gen['bridge_fn']}` refuses this configuration; the "
                "message is its reason.",
            ),
            (
                "RuntimeError",
                f"If `{gen['bridge_fn']}` fails and gives no reason.",
            ),
        ]
    return [
        (
            "RuntimeError",
            f"If `{gen['bridge_fn']}` cannot build the generator from "
            "this configuration.",
        )
    ]


#: The flags each fixed member of the composer type registers with, by
#: name. The method table renders them and the ``.pyi`` asks
#: `_stubs.positional_only` of them, so one entry decides both whether the
#: binding takes keywords and whether the stub says ``/`` (gh-2212).
COMPOSER_FLAGS = {
    "execute": "METH_VARARGS",
    "compose": "METH_VARARGS | METH_KEYWORDS",
    "from_json": "METH_VARARGS | METH_CLASS",
    "from_file": "METH_VARARGS | METH_CLASS",
}


#: The members a generating source gains (`members` reads this;
#: `tests/test_gh2838_member_collisions.py` holds it to
#: :func:`_source_gen_members`, which renders them).
SOURCE_GEN_NAMES = ("steps", "step", "reset")


def _source_gen_members(gen: dict) -> "list[dict]":
    """``steps`` / ``step`` / ``reset`` on a generating source, declared once.

    gh-1356. The ``.pyi`` and the runtime ``PyMethodDef`` each carried a
    hand-written sentence per member -- ``Generate *n* complex samples.``
    beside ``steps(n) -> complex64[n] — generate n samples standalone.`` --
    with nothing reconciling them, and neither said what the call raises,
    though the first ``steps()``/``step()`` builds the generator through
    ``bridge_fn`` and that can refuse. This is the one description both faces
    render, through the same numpy section builder object methods use
    (gh-642), so they cannot say two things.

    ``raises`` follows the generated C exactly: ``steps`` refuses a negative
    ``n`` before anything is built, and a refused build is ``ValueError`` with
    the project's reason when ``bridge_error_fn`` is declared (gh-1307) and
    ``RuntimeError`` otherwise. ``reset`` never builds -- it rewinds a
    generator that exists and is a no-op before the first call -- so it
    raises nothing.
    """
    build = (
        f"The first call builds the generator from this configuration, "
        f"through `{gen['bridge_fn']}`; later calls continue it, until a "
        "field or `fs` of this source is assigned (gh-2758): that drops it, "
        "and the next call builds it again from the new value, so the "
        "samples restart. `reset()` rewinds without rebuilding."
    )
    refused = _bridge_refused(gen)
    return [
        {
            "name": "steps",
            "flags": "METH_VARARGS",
            "params": [("n", "int")],
            "ret": "NDArray[np.complex64]",
            "block": DoxyBlock(
                brief="Generate the next *n* samples of this source on its "
                "own.",
                body=[build],
                params=[("n", "How many samples; 0 returns an empty array.")],
                returns="The samples, in order.",
            ),
            "raises": _merge_raises(
                [("ValueError", "If `n` is negative.")] + refused
            ),
        },
        {
            "name": "step",
            "flags": "METH_NOARGS",
            "params": [],
            "ret": "complex",
            "block": DoxyBlock(
                brief="Generate the next sample of this source on its own.",
                body=[build],
                returns="The sample.",
            ),
            "raises": refused,
        },
        {
            "name": "reset",
            "flags": "METH_NOARGS",
            "params": [],
            "ret": "None",
            "block": DoxyBlock(
                brief="Rewind the generator to sample 0.",
                body=[
                    "A no-op before the first `steps()`/`step()`, which "
                    "starts from sample 0 anyway."
                ],
            ),
            "raises": [],
        },
    ]


def _merge_raises(entries: "list[tuple[str, str]]") -> "list[tuple[str, str]]":
    """One ``Raises`` entry per exception, its conditions joined, in order.

    >>> _merge_raises([("ValueError", "If a."), ("RuntimeError", "If b."),
    ...                ("ValueError", "If c.")])
    [('ValueError', 'If a. If c.'), ('RuntimeError', 'If b.')]
    """
    out: dict[str, list[str]] = {}
    for exc, why in entries:
        out.setdefault(exc, []).append(why)
    return [(exc, " ".join(whys)) for exc, whys in out.items()]


def _source_gen_method_rows(tname: str, gen: dict) -> str:
    """The ``PyMethodDef`` rows for :func:`_source_gen_members` (gh-1356)."""
    rows = []
    for m in _source_gen_members(gen):
        sig = f"{m['name']}({', '.join(n for n, _ in m['params'])})"
        doc = _build_ml_doc(
            [
                f"{sig} -> {m['ret']}",
                "",
                *render_runtime_doc(
                    m["block"],
                    m["name"],
                    m["params"],
                    m["ret"],
                    raises=m["raises"],
                ),
            ]
        )
        rows.append(
            f'    {{"{m["name"]}", (PyCFunction){tname}_{m["name"]}, '
            f"{m['flags']},\n     {doc}}},"
        )
    return "\n".join(rows)


def _source_delegated(cfg: dict, module: str) -> dict:
    """The generator methods a generating source delegates, rendered.

    gh-2259. ``[module.X.source.generates] methods`` names methods the
    generator object declares; each is bound on the source type too, so a
    caller holding a ``Synth`` reaches ``prod`` without building a
    ``WfmSynth`` themselves. The binding is not re-written here: it is
    `make_methods_ctx`'s, the emitter that binds the method on the generator,
    called with the generator's own arguments and a
    :class:`~._context._methods.MethodHost` that moves only the C it is
    built around -- ``self`` is the source, the state is the generator
    ``steps`` builds and caches, and the guard builds it on first call
    through ``ensure_gen``, with ``steps``'s refusal. Its docs and ``.pyi``
    member are therefore the generator's, word for word.

    Returns the emitter's context (``extra_methods_c``,
    ``extra_methods_pymethoddef``, ``pyi_extra_methods``, ...) plus
    ``enum_tables`` for the lookups an enum parameter calls; ``{}`` when the
    source delegates nothing. What may be delegated is
    :func:`delegated_method_errors`'s to decide, at load.
    """
    gen = _source_generates(cfg, module)
    if not gen or not gen["methods"]:
        return {}
    from ._context import make_enum_tables_ctx, make_methods_ctx
    from ._context._methods import MethodHost
    from ._glue import component_ctx

    gname = gen["generator"]
    pkg = C.project_name(cfg)
    # The generator's class name, C stem, package and constructor example,
    # from the one builder its own binding renders from.
    gctx = component_ctx(cfg, gname, pkg)
    declared = {m["name"]: m for m in C.methods(cfg, gname)}
    methods = [declared[n] for n in gen["methods"]]
    tname = C.composer_source(cfg, module)["type_name"]
    host = MethodHost(
        prefix=f"{tname}_gen",
        self_class=tname,
        state="self->_gen",
        guard=(
            f"    if ({tname}_ensure_gen(self) < 0)\n        return NULL;\n"
        ),
        # The caller called the source, so its errors name the source; and
        # its first call builds the generator, so it can raise what that
        # build raises (the entries `steps` documents).
        who=tname,
        raises=tuple(_bridge_refused(gen)),
    )
    out = make_methods_ctx(
        gname,
        gctx["Component"],
        methods,
        pkg=pkg,
        module_dir=gctx["module_dir"],
        py_create_args=gctx.get("py_create_args", ""),
        no_state=C.is_no_state(cfg, gname),
        doc_blocks=cfg.get(gname, {}).get("_doc_blocks", {}),
        codecs=C.codecs(cfg),
        enums=C.enums(cfg),
        records=C.record_scope(cfg, gname),
        properties=C.properties(cfg, gname),
        csym=gctx["csym"],
        host=host,
        # gh-3073's `exclusive` is an object's key; a composer source's
        # delegated methods keep calls overlapping as before.
        exclusive=False,
        # The source has a reset() of its own (`SOURCE_GEN_NAMES`).
        no_reset=False,
    )
    out.update(
        make_enum_tables_ctx(
            gname, gctx["Component"], methods, enums=C.enums(cfg)
        )
    )
    return out


def _delegation_refusal(cfg: dict, gname: str, m: dict) -> str:
    """Why a source cannot bind its generator's method *m*, or ``""``.

    The source carries the generator's wrapper and its state, nothing more,
    so a method needing anything else from the generator's own type is
    refused rather than bound to half of it.
    """
    from . import _borrow
    from . import _codec
    from . import _record
    from . import _retain
    from ._builtins import absorbable_members

    if m["name"] in absorbable_members(cfg, gname):
        return (
            "it is one of the generator's built-in members, which the source "
            "does not delegate"
        )
    if truthy(m.get("varargs")) or truthy(m.get("manual_stub")):
        return (
            "its binding is hand-written in the generator's own extension, "
            "so jm has none to render onto the source"
        )
    if _borrow.is_borrow(m) or _borrow.is_release(m):
        return (
            "it lends memory the generator owns, and the source destroys its "
            "generator when it is re-initialised"
        )
    if _retain.retained(m):
        # gh-2327: the owner slot lives on the type the wrapper is bound to,
        # and the source rebuilds the generator that keeps the pointer.
        return (
            "it retains a capsule param, whose owner must outlive the "
            "generator, and the source destroys and rebuilds its generator"
        )
    # gh-2889: a record the generator's methods return by a declared struct
    # is a record all the same.
    if _record.is_record(_record.resolved(m, C.record_scope(cfg, gname))):
        return (
            "it returns a record type the generator's module publishes, "
            "which a second module cannot publish as the same type"
        )
    if _codec.is_codec_method(m):
        return (
            "its docstring is the author's text alone, with no Raises "
            "section for what building the generator raises"
        )
    return ""


def delegated_method_errors(cfg: dict) -> "list[str]":
    """Every ``[module.X.source.generates] methods`` entry jm cannot bind.

    gh-2259. Asked at load (`_config.load`), so a wrong name stops before
    anything is written. Each refusal names the entry:

    - ``methods`` that is not an array of strings, or names one twice;
    - a name the generator does not declare (``[[<generator>.methods]]``) --
      only a declared method has a binding to delegate;
    - a name that is already the source's own member: a field, ``fs``, a
      computed property, or the ``steps``/``step``/``reset`` generation
      binds -- two ``PyMethodDef`` rows or a row over a getset under one key,
      the second silently shadowing the first;
    - a declared method whose binding the source cannot carry
      (:func:`_delegation_refusal`).

    Examples
    --------
    >>> cfg = {"g": {"methods": [{"name": "prod", "batch": True}]},
    ...        "module": {"m": {"kind": "composer", "source": {
    ...            "type_name": "S", "fields": [{"name": "gain"}],
    ...            "generates": {"generator": "g", "bridge_fn": "b",
    ...                          "methods": ["prod", "gain", "nope"]}}}}}
    >>> for e in delegated_method_errors(cfg):
    ...     print(e.splitlines()[0])
    [module.m.source.generates] methods: 'gain' is already the source's field.
    [module.m.source.generates] methods: generator 'g' declares no method 'nope'.
    """
    errors: list[str] = []
    for mod in C.modules(cfg):
        if not C.is_composer_module(cfg, mod):
            continue
        src = C.composer_source(cfg, mod)
        g = src.get("generates")
        if not isinstance(g, dict) or "methods" not in g:
            continue
        where = f"[module.{mod}.source.generates] methods"
        names = g["methods"]
        if not isinstance(names, list) or not all(
            isinstance(n, str) for n in names
        ):
            errors.append(
                f"{where} = {names!r} must be an array of the generator's "
                "method names."
            )
            continue
        gname = str(g.get("generator") or "")
        declared = {
            str(m.get("name")): m
            for m in C.methods(cfg, gname)
            if isinstance(m, dict)
        }
        own = dict.fromkeys(
            (str(f.get("name")) for f in src.get("fields", []) or []),
            "field",
        )
        own["fs"] = "field"
        for c in src.get("computed", []) or []:
            own[str(c.get("name"))] = "computed property"
        # The names only: what each says does not depend on the bridge.
        for m in _source_gen_members({"bridge_fn": ""}):
            own[m["name"]] = "generation method"
        seen: set[str] = set()
        for n in names:
            if n in seen:
                errors.append(f"{where}: {n!r} is listed twice.")
                continue
            seen.add(n)
            if n in own:
                errors.append(
                    f"{where}: {n!r} is already the source's {own[n]}.\n"
                    "  Delegating it would bind a second member under that "
                    "name; drop it from the list."
                )
            elif n not in declared:
                errors.append(
                    f"{where}: generator {gname!r} declares no method {n!r}."
                    "\n  Only a [[" + gname + ".methods]] entry has a "
                    "binding to delegate; declared: "
                    + (", ".join(sorted(declared)) or "none")
                    + "."
                )
            else:
                why = _delegation_refusal(cfg, gname, declared[n])
                if why:
                    errors.append(
                        f"{where}: {n!r} cannot be delegated: {why}."
                    )
    return errors


def _bridge_refusal_c(gen: dict) -> str:
    """The C that reports a NULL from ``bridge_fn``, indented for ensure_gen.

    gh-1307. A bridge refuses for CONFIGURATION reasons -- a source with no
    payload, a frame the type cannot carry, a sweep with no span -- far more
    often than for memory, and every one of them used to surface as the same
    ``RuntimeError: <bridge_fn> returned NULL``, telling the caller neither the
    reason nor that it was their input. With ``bridge_error_fn`` declared the
    project states the reason and it is raised as ``ValueError``, the category
    gh-482 gave a refused ``create()``; a NULL reason keeps the old error, so a
    bridge that genuinely failed to allocate still says so.
    """
    fn = gen["bridge_fn"]
    efn = gen.get("bridge_error_fn")
    # gh-1706: the raise is `reason_raise_c`'s, the one emitter every
    # reason-carrying refusal shares; only how the reason is FETCHED differs
    # here -- a second call, rather than an out-param of the first.
    fallback = (
        "PyErr_SetString(PyExc_RuntimeError,\n"
        f'                "{fn} returned NULL");\n'
    )
    pending = pending_error_c("return -1;", 12)
    if not efn:
        return pending + reason_raise_c(fallback, indent=12)
    return (
        pending
        + f"            const char *why = {efn}(&self->src, self->fs);\n"
        + (reason_raise_c(fallback, "why", indent=12))
    )


def json_why(cfg: dict, module: str) -> "dict[str, bool]":
    """Which JSON factories take a trailing ``const char **why`` (gh-1706).

    ``[module.X.json] from_json_why`` / ``from_file_why`` declare that the
    delegated ``from_json_fn`` / ``from_file_fn`` has the reason-naming
    signature ``<state_t> *fn(const char *, const char **reason)``. The Python
    factory then passes ``&_why`` and a refusal raises the sentence the C
    wrote, through `reason_raise_c`; the generated C CLI passes it too and
    prints it. Undeclared, the one-argument call is unchanged.

    >>> json_why({"module": {"m": {"json": {"from_json_why": True}}}}, "m")
    {'from_json': True, 'from_file': False}
    """
    jtbl = cfg.get("module", {}).get(module, {}).get("json", {})
    return {
        "from_json": truthy(jtbl.get("from_json_why")),
        "from_file": truthy(jtbl.get("from_file_why")),
    }


def composer_create_fn(cfg: dict, module: str) -> str:
    """The C function every composer face builds the state with (gh-1758).

    ``[module.X] create_fn`` names it when the backing's constructor is not
    ``<backing>_create`` -- an author-named function, so it is used exactly
    as written and never prefixed (``_csym.AUTHOR_NAMED_KEYS``). Unset, it
    is ``<backing>_create`` spelled through the backing's stem (gh-1685).
    The lookup is `_config.module_create_fn`'s, the one a handle's
    ``create_fn`` goes through; only the default differs.

    >>> cfg = {"module": {"m": {"kind": "composer", "backing": "wfm"}}}
    >>> composer_create_fn(cfg, "m")
    'wfm_create'
    >>> cfg["module"]["m"]["create_fn"] = "wfm_make"
    >>> composer_create_fn(cfg, "m")
    'wfm_make'
    """
    sym = CSYM.backing_stem(cfg, C.capsule_backing(cfg, module))
    return C.module_create_fn(cfg, module, f"{sym}_create")


def create_why(cfg: dict, module: str) -> bool:
    """Whether the composer's create names its refusal (gh-1755).

    ``[module.X] create_why = true`` declares that `composer_create_fn` --
    the author's ``create_fn``, or the ``<backing>_create`` default -- takes
    a trailing ``const char **why``: the constructor's form of
    ``[module.X.json] from_json_why`` (gh-1706), a switch on the function
    the manifest already names, not a second name. Every face that builds a
    composer from segments then passes the reason through `_create_call`,
    and a refusal raises -- or, in the C CLI, prints -- the sentence the C
    wrote. Undeclared, every call is the four-argument one.

    >>> create_why({"module": {"m": {"create_why": True}}}, "m")
    True
    >>> create_why({"module": {"m": {}}}, "m")
    False
    """
    return _keys.truthy(
        cfg.get("module", {}).get(module, {}).get("create_why")
    )


def _create_call(cfg: dict, module: str, args: str, why: str) -> str:
    """The create call every composer face makes (gh-1755, gh-1758).

    The one spelling of "build the state from segments": the ``Composer``
    constructor, the generated JSON record and the c-face CLI each render
    their call here, so `composer_create_fn` and the `create_why` switch
    reach all of them or none. *why* is the ``const char **`` expression the
    site owns -- ``&_why`` for a local, the record's ``why`` parameter --
    and is passed only under `create_why`; without the switch the call is
    the four-argument one, byte-identical to before.

    >>> cfg = {"module": {"m": {"kind": "composer", "backing": "wfm"}}}
    >>> _create_call(cfg, "m", "segs, n, repeat, continuous", "&_why")
    'wfm_create(segs, n, repeat, continuous)'
    >>> cfg["module"]["m"].update(create_fn="wfm_make", create_why=True)
    >>> _create_call(cfg, "m", "segs, n, repeat, continuous", "&_why")
    'wfm_make(segs, n, repeat, continuous, &_why)'
    """
    tail = f", {why}" if create_why(cfg, module) else ""
    return f"{composer_create_fn(cfg, module)}({args}{tail})"


def _factory_refusal_c(
    sym: str,
    fn: str,
    arg: str,
    category: str,
    why: bool,
    release: str = "",
) -> str:
    """``st = fn(arg); if (!st) raise`` for one JSON factory (gh-1706).

    *release* runs after the call and before the test (``from_file``'s path
    object). With *why* the call gains a trailing ``&_why`` and the raise
    carries it; without, the text is what the factory always emitted.
    """
    tail = f", {WHY_C_ARG}" if why else ""
    return (
        (f"    {WHY_DECL}\n" if why else "")
        + f"    {sym}_state_t *st = {fn}({arg}{tail});\n"
        + release
        + "    if (!st) {\n"
        + pending_error_c("return NULL;")
        + reason_raise_c(
            f'PyErr_SetString(PyExc_{category}, "{fn} failed");\n',
            WHY_LOCAL if why else "",
        )
        + "        return NULL;\n"
        "    }\n"
    )


def _source_computed(cfg: dict, module: str) -> list[dict]:
    """The source's computed (derived) read-only properties (feature 6).

    ``[[module.X.source.computed]]`` adds a **read-only** attribute on the source
    type whose value is computed in C from the struct — a derived quantity that
    is not a stored field (so it never goes stale when the fields it depends on
    are mutated). Each entry:

    ``name``    the Python attribute (e.g. ``"n_samples"``);
    ``type``    the C return type (``size_t`` / ``double`` / ``int`` / …),
                converted to Python like any scalar field;
    ``fn``      a straight-C function ``<type> fn(const <struct> *)`` the project
                writes (the derivation — no CPython); jm emits the getset that
                calls it.

    Optional ``doc`` (getset docstring). Generic — mirrors ``generates``'s
    project-C-function seam; returns ``[]`` when none are declared.

    A computed name repeating a stored field or another computed property
    is refused by ``_config.duplicate_name_errors`` (gh-2804), one row over
    both lists, before anything renders. The always-present ``fs`` is no
    row in either, so a computed property named for it is refused here:
    both would emit ``<Source>_get_fs``."""
    computed = list(C.composer_source(cfg, module).get("computed", []))
    if any(c["name"] == "fs" for c in computed):
        raise ValueError(
            "computed source property name collides with the source's fs: "
            "fs is the source type's own property; rename the computed one"
        )
    return computed


def render_source_type(cfg: dict, module: str) -> str:
    """Emit the source ``PyTypeObject`` (e.g. ``Synth``): a config object
    wrapping the backing C struct, with a keyword ``tp_init``, per-field getset
    (enum fields as strings, scalars as numbers, a ``bytes`` buffer), and the
    factory module functions (``tone`` / ``bpsk`` / …) that preset the
    discriminant enum field."""
    src = C.composer_source(cfg, module)
    struct = src["struct"]
    tname = src["type_name"]  # Python class name, e.g. "Synth"
    fields = _source_fields(cfg, module)
    # gh-2678: the trailing `fs` argument's one declaration.
    fs_row = source_fs(cfg, module)
    pkg = C.project_name(cfg)
    pkg_path = C.module_package_resolved(cfg, module)
    dotted = f"{pkg}.{pkg_path.replace('/', '.')}.{tname}"

    obj = f"{tname}Object"
    type_obj = f"{tname}Type"

    # Optional standalone generation: the source delegates to a *composed
    # generator* object, built once from the source struct by a project-provided
    # straight-C bridge function (no CPython glue). jm emits the steps/step/reset
    # plumbing; the bridge encodes the construction algorithm. Generic — any
    # source-of-a-generator opts in via [module.X.source.generates].
    gen = _source_generates(cfg, module)

    # Feature 2 — input ergonomics, generated into tp_init so the .so is the API:
    #  (a) field aliases: a ctor kwarg accepted as a stand-in for the canonical
    #      field (e.g. f_start -> freq); folded before parsing, both-given errors.
    #  (b) bit_pattern coercion: a bytes field accepts a 0/1 pattern as bytes, a
    #      binary/hex string ("0101" / "0xAA55"), or a sequence of ints.
    aliases = [(a, f["name"]) for f in fields for a in f.get("aliases", [])]
    bits_coerce = any(is_bit_pattern(f) for f in fields)
    # gh-1736: jm's own str grammar, only while some field still reads it.
    bits_grammar = uses_builtin_bit_grammar(fields)
    # gh-1709: a field naming `coerce_str_fn` reads a str through the
    # project's function, in an attach of its own that hands everything else
    # to the shared `_attach_bytes`. Every other field keeps calling that one
    # directly, so a source that names none renders as it always did. One
    # attach per distinct function, however many fields name it (gh-1736).
    host_attach = "".join(
        _host_attach_c(fn)
        for fn in dict.fromkeys(coerce_str_fn(f) for f in fields)
        if fn
    )

    def _attach_call(
        f: dict, dst: str, n_dst: str, value: str = "value"
    ) -> str:
        """The call converting *value* into field *f*'s buffer.

        gh-2696: while some field coerces, the coercer takes a fourth
        argument -- the name of a bit_pattern field, by which it refuses an
        element that is not 0 or 1, or ``NULL`` for a plain bytes field.
        """
        fn = coerce_str_fn(f)
        call = host_coercer(fn) if fn else "_attach_bytes"
        bits = ""
        if bits_coerce:
            bits = f', "{f["name"]}"' if is_bit_pattern(f) else ", NULL"
        return f"{call}({dst}, {n_dst}, {value}{bits})"

    parts: list[str] = []

    # struct: backing config + an extra fs (segment owns it in composition, but
    # the source carries it for standalone use). With generation, a lazily-built
    # composed-generator handle (NULL until the first steps/step) rides along.
    gen_field = f"\n    {gen['state_type']} *_gen;" if gen else ""
    follows_field = _fs_follows_c(
        cfg,
        module,
        "\n    int      _jm_fs_follows; /* gh-3119: fs is the segment's */",
    )
    parts.append(f"""typedef struct {{
    PyObject_HEAD
    {struct} src;
    double   fs;{follows_field}{gen_field}
{_inflight.struct_field() if gen else ""}}} {obj};
""")

    # dealloc — destroy any built generator, then free every owned buffer
    # field (a bytes pattern and/or a complex stream).
    gen_dtor = (
        f"    if (self->_gen) {gen['destroy_fn']}(self->_gen);\n"
        if gen
        else ""
    )
    free_bufs = "".join(
        "    free({}self->src.{});\n".format(
            "(void *)" if buffer_is_relocated(f) else "",
            buffer_members(f)[0],
        )
        for f in fields
        if _field_is_buffer(f)
    ) + "".join(
        # gh-1711: the source owns an owned pointer's value outright.
        "    {0.free_fn}(({0.ctype})self->src.{0.member});\n".format(
            owned_ptr(cfg, f)
        )
        for f in fields
        if _field_is_owned_ptr(f)
    )
    parts.append(f"""static void
{tname}_dealloc({obj} *self)
{{
{gen_dtor}{free_bufs}{_inflight.free("self") if gen else ""}    Py_TYPE(self)->tp_free((PyObject *)self);
}}
""")

    # tp_init — keyword args, all optional with manifest defaults.
    kwlist = ", ".join(f'"{f["name"]}"' for f in fields)
    fmt = "|" + "".join(_field_fmt(f) for f in fields) + "d"  # trailing fs
    decls: list[str] = []
    addrs: list[str] = []
    # gh-2035: a scalar's conversion out of its `parse_type` local, emitted
    # before the field is stored; empty where the type parses into its own.
    convs: dict[str, str] = {}
    for f in fields:
        n = f["name"]
        if _field_is_enum(f):
            default = f.get("default", "")
            decls.append(f'    const char *{n} = "{default}";')
            addrs.append(f"&{n}")
        elif _field_is_buffer(f) or f.get("_ranged") or _field_is_owned_ptr(f):
            decls.append(f"    PyObject *{n} = NULL;")
            addrs.append(f"&{n}")
        else:
            # gh-2035: the one tuple-parse slot, whose format char is the
            # one `_field_fmt` put in `fmt` above.
            decl, _fc, addr, convs[n] = scalar_arg_c(
                n, f["type"], f.get("default") or "", fail="return -1;"
            )
            decls.append(decl)
            addrs.append(addr)
    decls_s = "\n".join(decls)
    addrs_s = ", ".join(addrs)

    # post-parse: validate enums into the struct ints, assign scalars, attach
    # bytes -- all into `_jm_copy`, a copy of the source (gh-2864). Nothing is
    # committed until every field has converted and `check_fn` (gh-2856)
    # has passed, so a refused `__init__` -- re-run on a live source too --
    # leaves the source as it was. The copy's owned members start cleared,
    # so a refusal frees exactly what this call converted into it.
    assign: list[str] = []
    attach: list[str] = []
    # Per owned member: clearing it in `_jm_copy`, and freeing it from a struct.
    owned_clear: list[str] = []
    owned_free: list[str] = []
    for f in fields:
        if _field_is_buffer(f):
            _p, _l = buffer_members(f)
            _cfree = "(void *)" if buffer_is_relocated(f) else ""
            owned_clear += [
                f"    _jm_copy.{_p} = NULL;",
                f"    _jm_copy.{_l} = 0;",
            ]
            owned_free.append(f"free({_cfree}{{src}}.{_p});")
        elif _field_is_owned_ptr(f):
            op = owned_ptr(cfg, f)
            owned_clear.append(f"    _jm_copy.{op.member} = NULL;")
            owned_free.append(
                f"{op.free_fn}(({op.ctype}){{src}}.{op.member});"
            )

    def _release(src: str) -> str:
        """The statements freeing every owned member of *src*."""
        return "".join(f.format(src=src) + "\n" for f in owned_free)

    init_fail = _release("_jm_copy") + "return -1;"
    for f in fields:
        n = f["name"]
        if _field_is_enum(f):
            e = f["enum"]
            _v = _enumc.validate_c(
                n,
                e,
                C.enums(cfg),
                result="_i",
                fail="return -1;",
                indent="        ",
            )
            assign.append(f"    {{\n{_v}\n        _jm_copy.{n} = _i;\n    }}")
        elif truthy(f.get("bytes")):
            # Per-field destination: several bytes fields on one source
            # (e.g. a DSSS burst's acq_code/data_code/sync + payload) must
            # each land in their own struct arrays, not all in `bits`.
            _p, _l = buffer_members(f)
            _cast = "(uint8_t **)" if buffer_is_relocated(f) else ""
            attach.append(
                f"    if (!{_attach_call(f, f'{_cast}&_jm_copy.{_p}', f'&_jm_copy.{_l}', n)})"
                " {\n" + textwrap.indent(init_fail, " " * 8) + "\n    }"
            )
        elif truthy(f.get("complex")) or _field_is_owned_ptr(f):
            attach.append(
                f"    if (!_attach_{n}(&_jm_copy, {n})) {{\n"
                + textwrap.indent(init_fail, " " * 8)
                + "\n    }"
            )
        elif f.get("_ranged"):
            ct = f["type"]
            default = f.get("default", "0")
            # gh-2224: each bound by the field's own type row.
            parse = _range_parse_c(
                f,
                _number_meta(ct, _row(module, "source.fields", n)),
                n,
                f"_jm_copy.{n}",
                "_jm_copy.ranged",
                "return -1;",
                indent="        ",
            )
            # gh-2864: an absent pair is the scalar default, so a re-init
            # does not keep the range a previous call set.
            assign.append(f"""    if ({n} != NULL) {{
{parse}    }} else {{
        _jm_copy.{n} = ({ct}){default};
        _jm_copy.ranged &= ~(unsigned){f["_ranged"]};
    }}""")
        else:
            assign.append(
                (f"{convs[n]}\n" if convs[n] else "")
                + f"    _jm_copy.{n} = {n};"
            )
    # Every conversion that can refuse with nothing allocated runs first;
    # then the owned buffers, each refusal freeing what came before it.
    assign = [
        f"    {struct} _jm_copy = self->src;",
        *owned_clear,
        *assign,
        *attach,
    ]
    assign_s = "\n".join(assign)

    store_bits = """    *dst   = buf;
    *n_dst = (size_t)nb;
    return 1;"""
    # A plain bytes field takes a `bytes` and nothing else. This one body is
    # all of a non-coercing source's attach, and in a coercing source it is
    # what a plain field (`bits` NULL) runs, so a plain field takes the same
    # values whatever its siblings declare (gh-2701): the str grammar and the
    # int-sequence branch below are a bit_pattern field's alone.
    plain_body = f"""    if (!PyBytes_Check(obj)) {{
        PyErr_SetString(PyExc_TypeError, "bits must be bytes or None");
        return 0;
    }}
    Py_ssize_t nb = PyBytes_GET_SIZE(obj);
    if (nb <= 0)
        return 1;
    uint8_t *buf = (uint8_t *)malloc((size_t)nb);
    if (!buf) {{
        PyErr_NoMemory();
        return 0;
    }}
    memcpy(buf, PyBytes_AS_STRING(obj), (size_t)nb);
{store_bits}"""
    if bits_coerce and bits_grammar:
        attach_doc = (
            "Coerce a 0/1 pattern (bytes | binary/hex str | int sequence)"
        )
        seq_err = "bits must be bytes, a 0/1 string, or a sequence of ints"
    elif bits_coerce:
        # gh-1736: every bit_pattern field reads its str through the project,
        # so jm's grammar would be read by nobody.
        attach_doc = "Coerce a 0/1 pattern (bytes | int sequence) or None"
        seq_err = "bits must be bytes or a sequence of ints"
    if bits_coerce:
        # gh-2706: the str is read by the one grammar (`bit_text_c`) the
        # c-face CLI's flag reads too; a refused character is worded by the
        # one sentence both faces share.
        str_grammar = (
            f"""    if (PyUnicode_Check(obj)) {{
        Py_ssize_t slen;
        const char *s = PyUnicode_AsUTF8AndSize(obj, &slen);
        if (!s)
            return 0;
        uint8_t *buf = (uint8_t *)malloc(slen ? 4 * (size_t)slen : 1);
        if (!buf) {{ PyErr_NoMemory(); return 0; }}
        size_t nb = 0, at = 0;
        const char *reason = NULL;
        if (!{BIT_TEXT_FN}(s, (size_t)slen, 1, buf, &nb, &at, &reason)) {{
            free(buf);
            PyErr_Format(PyExc_ValueError, "%s: {BIT_TEXT_REFUSAL}",
                         bits, at, (unsigned char)s[at], reason);
            return 0;
        }}
{store_bits}
    }}
"""
            if bits_grammar
            else ""
        )
        # gh-2696: one rule for a bit_pattern field (`bits` non-NULL) in
        # both branches -- an element that is not 0 or 1 is refused. The
        # bytes branch copied it as it was and the int branch mapped it to
        # `v != 0`, so `bytes([8])` and `[8]` were different values.
        attach_body = f"""    if (!bits) {{
{textwrap.indent(plain_body, "    ")}
    }}
    if (PyBytes_Check(obj)) {{
        Py_ssize_t nb = PyBytes_GET_SIZE(obj);
        if (nb <= 0)
            return 1;
        const uint8_t *in = (const uint8_t *)PyBytes_AS_STRING(obj);
        for (Py_ssize_t i = 0; i < nb; i++)
            if (in[i] > 1) {{
{bit_refusal_c("bits", "i", "in[i]", " " * 16)}
                return 0;
            }}
        uint8_t *buf = (uint8_t *)malloc((size_t)nb);
        if (!buf) {{ PyErr_NoMemory(); return 0; }}
        memcpy(buf, PyBytes_AS_STRING(obj), (size_t)nb);
{store_bits}
    }}
{str_grammar}    {{
        PyObject *seq = PySequence_Fast(
            obj, "{seq_err}");
        if (!seq)
            return 0;
        Py_ssize_t nb = PySequence_Fast_GET_SIZE(seq);
        uint8_t *buf = (uint8_t *)malloc(nb ? (size_t)nb : 1);
        if (!buf) {{ Py_DECREF(seq); PyErr_NoMemory(); return 0; }}
        for (Py_ssize_t i = 0; i < nb; i++) {{
            long v = PyLong_AsLong(PySequence_Fast_GET_ITEM(seq, i));
            if (v == -1 && PyErr_Occurred()) {{
                free(buf);
                Py_DECREF(seq);
                return 0;
            }}
            if (v != 0 && v != 1) {{
                free(buf);
                Py_DECREF(seq);
{bit_refusal_c("bits", "i", "v", " " * 16)}
                return 0;
            }}
            buf[i] = (uint8_t)v;
        }}
        Py_DECREF(seq);
{store_bits}
    }}"""
    else:
        attach_doc = "Copy a Python bytes (0/1 pattern) or None"
        attach_body = plain_body

    # Alias-folding preamble (feature 2a): rename alias kwargs to their canonical
    # field before parsing. kwds is copied only when an alias is actually present
    # (the common no-alias call pays nothing).
    if aliases:
        folds = []
        for a, canon in aliases:
            folds.append(f"""        {{
            PyObject *_a = PyDict_GetItemString(kwds, "{a}");
            if (_a) {{
                if (!_kw_owned) {{
                    _kw = PyDict_Copy(kwds);
                    if (!_kw) return -1;
                    _kw_owned = 1;
                }}
                if (PyDict_GetItemString(_kw, "{canon}")) {{
                    PyErr_SetString(PyExc_TypeError,
                        "{canon} and {a} are aliases — pass only one");
                    Py_DECREF(_kw);
                    return -1;
                }}
                if (PyDict_SetItemString(_kw, "{canon}", _a) < 0
                    || PyDict_DelItemString(_kw, "{a}") < 0) {{
                    Py_DECREF(_kw);
                    return -1;
                }}
            }}
        }}""")
        alias_pre = (
            "    PyObject *_kw = kwds;\n    int _kw_owned = 0;\n"
            "    if (kwds) {\n" + "\n".join(folds) + "\n    }\n"
        )
        parse_kw = "_kw"
        parse_fail = (
            "        if (_kw_owned) Py_DECREF(_kw);\n        return -1;"
        )
        parse_ok = "    if (_kw_owned) Py_DECREF(_kw);\n"
    else:
        alias_pre = ""
        parse_kw = "kwds"
        parse_fail = "        return -1;"
        parse_ok = ""

    # One _attach_<name> per complex64 stream field — coerce a numpy complex64
    # array (or None) into an owned src-><name> / src->n_<name>.
    for f in fields:
        if not truthy(f.get("complex")):
            continue
        cn = f["name"]
        # gh-1184: a complex stream is the same owned pointer/length pair a
        # `bytes` field is, so it reads its members from the same helper —
        # otherwise `c_ptr` would relocate the dealloc free (which is shared)
        # and not the attach, and the two would free different members.
        cp, cl = buffer_members(f)
        # Padded so the two assignments line up as they always have; for the
        # default members that reproduces the previous output byte for byte,
        # which matters because a composer's glue is overwritten wholesale and
        # has no sacred fragment to absorb cosmetic churn.
        _w = max(len(cp), len(cl))
        cpp, clp = cp.ljust(_w), cl.ljust(_w)
        cfree = "(void *)" if buffer_is_relocated(f) else ""
        parts.append(f"""/* Copy a numpy complex64 array (or None) into \
src->{cp} (owned). */
static int
_attach_{cn}({struct} *src, PyObject *obj)
{{
    free({cfree}src->{cp});
    src->{cpp} = NULL;
    src->{clp} = 0;
    if (!obj || obj == Py_None)
        return 1;
    PyArrayObject *_arr = {_coerce.array_arg("obj", "NPY_COMPLEX64", "NPY_ARRAY_C_CONTIGUOUS | NPY_ARRAY_FORCECAST", cn)};
    if (!_arr)
        return 0;
    Py_ssize_t _n = PyArray_SIZE(_arr);
    if (_n <= 0) {{ Py_DECREF(_arr); return 1; }}
    float _Complex *_buf
        = (float _Complex *)malloc((size_t)_n * sizeof *_buf);
    if (!_buf) {{ Py_DECREF(_arr); PyErr_NoMemory(); return 0; }}
    memcpy(_buf, PyArray_DATA(_arr), (size_t)_n * sizeof *_buf);
    Py_DECREF(_arr);
    src->{cpp} = _buf;
    src->{clp} = (size_t)_n;
    return 1;
}}
""")

    # gh-1711: one `_attach_<name>` per owned-pointer field, shared by the
    # constructor and the setter so the two cannot bind differently.
    for f in fields:
        if _field_is_owned_ptr(f):
            parts.append(_owned_ptr_attach_c(cfg, struct, f))

    # Two things this banner has to avoid, both invisible here and loud in
    # every downstream build. `*dst/*n_dst` puts a `/*` inside the block
    # comment, which every compiler warns on (-Wcomment) because that is what
    # an unterminated comment looks like; and `attach_doc` runs to 59 columns,
    # so it only fits under 80 on a line of its own.
    # gh-2696: a coercing source's attach also takes the field's name when
    # it is a bit_pattern field, NULL otherwise (see `_attach_call`).
    bits_doc, bits_param = "", ""
    if bits_coerce:
        bits_doc = (
            "\n * A bit_pattern field passes its name as bits, and an element"
            "\n * that is not 0 or 1 is refused by it (gh-2696); a plain"
            "\n * field passes NULL and takes only bytes (gh-2701)."
        )
        bits_param = ",\n              const char *bits"
    # gh-2706: the grammar the str branch reads, ahead of its one caller.
    grammar_c = bit_text_c() + "\n" if bits_coerce and bits_grammar else ""
    attach_bytes_c = f"""{grammar_c}/* {attach_doc}
 * into an owned *dst and *n_dst (one shared coercer; each bytes field
 * passes its own struct destination).{bits_doc} */
static int
_attach_bytes(uint8_t **dst, size_t *n_dst, PyObject *obj{bits_param})
{{
    free(*dst);
    *dst   = NULL;
    *n_dst = 0;
    if (!obj || obj == Py_None)
        return 1;
{attach_body}
}}
"""
    # gh-2274: the one replacement of an owned buffer, for the property
    # setter and `__init__` both (see `_replace_c`).
    replace_c = ""

    def _replace_check(free: str) -> str:
        """gh-2856: the copy's check, freeing what was converted into it."""
        return check_c(
            cfg,
            module,
            "&_jm_copy",
            free.format(src="_jm_copy") + "\nreturn 0;",
        )

    for f in fields:
        n = f["name"]
        gd = gen["destroy_fn"] if gen else ""
        if truthy(f.get("bytes")):
            _p, _l = buffer_members(f)
            _cast = "(uint8_t **)" if buffer_is_relocated(f) else ""
            _cfree = "(void *)" if buffer_is_relocated(f) else ""
            replace_c += "\n" + _replace_c(
                tname,
                obj,
                struct,
                n,
                [(_p, "NULL"), (_l, "0")],
                _attach_call(f, f"{_cast}&_jm_copy.{_p}", f"&_jm_copy.{_l}"),
                "free(" + _cfree + "{src}." + _p + ");",
                gd,
                _replace_check("free(" + _cfree + "{src}." + _p + ");"),
            )
        elif truthy(f.get("complex")):
            _p, _l = buffer_members(f)
            _cfree = "(void *)" if buffer_is_relocated(f) else ""
            replace_c += "\n" + _replace_c(
                tname,
                obj,
                struct,
                n,
                [(_p, "NULL"), (_l, "0")],
                f"_attach_{n}(&_jm_copy, value)",
                "free(" + _cfree + "{src}." + _p + ");",
                gd,
                _replace_check("free(" + _cfree + "{src}." + _p + ");"),
            )
        elif _field_is_owned_ptr(f):
            op = owned_ptr(cfg, f)
            replace_c += "\n" + _replace_c(
                tname,
                obj,
                struct,
                n,
                [(op.member, "NULL")],
                f"_attach_{n}(&_jm_copy, value)",
                f"{op.free_fn}(({op.ctype})" + "{src}." + op.member + ");",
                gd,
                _replace_check(
                    f"{op.free_fn}(({op.ctype})" + "{src}." + op.member + ");"
                ),
            )

    # gh-2856: the whole struct, once every field is in it -- the copy,
    # so a refusal leaves a live source as it was (gh-2864).
    init_check = check_c(cfg, module, "&_jm_copy", init_fail)
    # gh-2864: the commit. Only now does it wait for a running `steps()`
    # and drop the generator built from the config being replaced; then
    # the old owned members go, and the copy is the source.
    commit = ""
    if gen:
        commit = _inflight.wait(
            "self", init_fail.replace("\n", " "), "    "
        ) + _gen_drop_c(gen["destroy_fn"])
    commit += textwrap.indent(_release("self->src"), "    ")
    commit += "    self->src = _jm_copy;\n    self->fs = fs;\n"
    commit += _fs_follows_c(cfg, module, "    self->_jm_fs_follows = 0;\n")
    parts.append(
        attach_bytes_c
        + f"""{host_attach}{replace_c}
static int
{tname}_init({obj} *self, PyObject *args, PyObject *kwds)
{{
    static char *kwlist[] = {{{kwlist}, "fs", NULL}};
{decls_s}
    double fs = {fs_row["default"]};
{alias_pre}    if (!PyArg_ParseTupleAndKeywords(args, {parse_kw}, "{fmt}", kwlist,
            {addrs_s}, &fs)) {{
{parse_fail}
    }}
{parse_ok}{assign_s}
{init_check}{commit}    return 0;
}}
"""
    )

    # getset table.
    getset_fns: list[str] = []
    getset_rows: list[str] = []
    # gh-2856: what a plain setter runs against its copy `_c` before it
    # commits; "" without a `check_fn`.
    chk = check_c(cfg, module, "&_jm_copy", "return -1;")
    # gh-2758: a setter of a generating source waits for a running steps()
    # and drops the generator its old value built; "" without `generates`.
    _gd = gen["destroy_fn"] if gen else ""
    for f in fields:
        n = f["name"]
        # gh-2753: a `set_fn` on a field with no single value is refused
        # here as at load, whichever branch below the field takes.
        set_fn(f, module, "source")
        # gh-2710: what the getter converts -- the member, or the project's
        # get_fn at the source's rate. Refused here on a field kind with no
        # scalar read; nothing but the read below changes.
        acc = _read_acc(f, f"self->src.{n}", "&self->src", "fs")
        if _field_is_enum(f):
            e = f["enum"]
            # gh-1026: the shared refusal, so a property setter and a
            # constructor argument for the same enum say the same thing.
            _enum_set = _enumc.validate_c(
                n,
                e,
                C.enums(cfg),
                src="s",
                result="_i",
                fail="return -1;",
            )
            # gh-1450: checked, and searched when the enum binds C
            # constants -- this indexed the table blind.
            _dec = _enumc.decode_c(n, e, acc, C.enums(cfg))
            getset_fns.append(f"""{_source_getter_c(tname, obj, f, _dec)}
static int
{tname}_set_{n}({obj} *self, PyObject *value, void *closure)
{{
    (void)closure;
    const char *s = PyUnicode_AsUTF8(value);
    if (!s) return -1;
{_enum_set}
{_store_c(f, f"self->src.{n}", "&self->src", "_i", struct, chk, _gd)}
    return 0;
}}""")
            getset_rows.append(
                f'    {{"{n}", (getter){tname}_get_{n}, '
                f"(setter){tname}_set_{n}, {_field_doc_c(f)}, NULL}},"
            )
        elif truthy(f.get("bytes")):
            _p, _l = buffer_members(f)
            _cast = "(uint8_t **)" if buffer_is_relocated(f) else ""
            # gh-2718: a field naming `get_fn` reads through it, so a member
            # that describes its bits (a NULL pointer with a length) reads
            # as the bits it stands for rather than None. Its body spells the
            # rate `fs`, so `_source_getter_c` puts it in `<Src>_read_<n>`,
            # which a flat Segment read calls at the segment's fs (gh-2717).
            if get_fn(f):
                _fn = get_fn(f)
                _render = _bytes_render_c(
                    f,
                    "&self->src",
                    "fs",
                    "_g",
                    "return PyErr_NoMemory();",
                    "return PyErr_Format(PyExc_RuntimeError,\n"
                    f'            "{_fn}() sized {n} as %zu elements, '
                    'then wrote another count",\n'
                    "            _g_n);",
                    "    ",
                )
                _read = f"""{_render}
    if (!_g)
        Py_RETURN_NONE;
    PyObject *_r = PyBytes_FromStringAndSize(
        (const char *)_g, (Py_ssize_t)_g_n);
    free(_g);
    return _r;"""
            else:
                _read = f"""    if (self->src.{_p} && self->src.{_l})
        return PyBytes_FromStringAndSize(
            (const char *)self->src.{_p}, (Py_ssize_t)self->src.{_l});
    Py_RETURN_NONE;"""
            getset_fns.append(f"""{_source_getter_c(tname, obj, f, _read)}
static int
{tname}_set_{n}({obj} *self, PyObject *value, void *closure)
{{
    (void)closure;
    return {tname}_replace_{n}(self, value) ? 0 : -1;
}}""")
            getset_rows.append(
                f'    {{"{n}", (getter){tname}_get_{n}, '
                f"(setter){tname}_set_{n}, {_field_doc_c(f)}, NULL}},"
            )
        elif _field_is_owned_ptr(f):
            # gh-1711: read as the text form, which is the one generic value
            # that round-trips through the setter and the record; a host
            # class cannot be built from a pointer across a separately
            # compiled `.so`. Assigned as None, text or a capsule.
            op = owned_ptr(cfg, f)
            getset_fns.append(f"""static PyObject *
{tname}_get_{n}({obj} *self, void *closure)
{{
    (void)closure;
    if (!self->src.{op.member})
        Py_RETURN_NONE;
    char *_t = {op.format_fn}(self->src.{op.member});
    if (!_t) {{
        PyErr_SetString(PyExc_RuntimeError, "{op.format_fn} returned NULL");
        return NULL;
    }}
    PyObject *_r = PyUnicode_FromString(_t);
    free(_t);
    return _r;
}}
static int
{tname}_set_{n}({obj} *self, PyObject *value, void *closure)
{{
    (void)closure;
    return {tname}_replace_{n}(self, value) ? 0 : -1;
}}""")
            getset_rows.append(
                f'    {{"{n}", (getter){tname}_get_{n}, '
                f"(setter){tname}_set_{n}, {_field_doc_c(f)}, NULL}},"
            )
        elif truthy(f.get("complex")):
            _p, _l = buffer_members(f)
            getset_fns.append(f"""static PyObject *
{tname}_get_{n}({obj} *self, void *closure)
{{
    (void)closure;
    if (self->src.{_p} && self->src.{_l}) {{
        npy_intp _d[1] = {{(npy_intp)self->src.{_l}}};
        PyObject *_a = PyArray_SimpleNew(1, _d, NPY_COMPLEX64);
        if (!_a) return NULL;
        memcpy(PyArray_DATA((PyArrayObject *)_a), self->src.{_p},
               self->src.{_l} * sizeof(float _Complex));
        return _a;
    }}
    Py_RETURN_NONE;
}}
static int
{tname}_set_{n}({obj} *self, PyObject *value, void *closure)
{{
    (void)closure;
    return {tname}_replace_{n}(self, value) ? 0 : -1;
}}""")
            getset_rows.append(
                f'    {{"{n}", (getter){tname}_get_{n}, '
                f"(setter){tname}_set_{n}, {_field_doc_c(f)}, NULL}},"
            )
        elif f.get("_ranged"):
            # scalar, or (lo, hi) when the field's ranged bit is set; each
            # bound by the field's own type row (gh-2224).
            flag = f["_ranged"]
            meta = _number_meta(f["type"], _row(module, "source.fields", n))
            dst = f"self->src.{n}"
            pair = _range_return_c(meta, dst)
            # gh-2856: with a `check_fn`, the pair is parsed into a copy,
            # checked whole, and committed only when it passes.
            parse = _range_parse_c(
                f,
                meta,
                "value",
                f"_jm_copy.{n}" if chk or _gd else dst,
                "_jm_copy.ranged" if chk or _gd else "self->src.ranged",
                "return -1;",
            )
            if chk or _gd:
                parse = (
                    f"    {struct} _jm_copy = self->src;\n{parse}{chk}"
                    + (_gen_wait_c() if _gd else "")
                    + "    self->src = _jm_copy;\n"
                    + (_gen_drop_c(_gd) if _gd else "")
                )
            _body = (
                f"    if (self->src.ranged & {flag})\n{pair}\n"
                f"    return {meta['to_py'](acc)};"
            )
            getset_fns.append(f"""{_source_getter_c(tname, obj, f, _body)}
static int
{tname}_set_{n}({obj} *self, PyObject *value, void *closure)
{{
    (void)closure;
{parse}    return 0;
}}""")
            getset_rows.append(
                f'    {{"{n}", (getter){tname}_get_{n}, '
                f"(setter){tname}_set_{n}, {_field_doc_c(f)}, NULL}},"
            )
        else:
            # gh-2035: the constructor's conversion, by the declared type.
            # This hand-picked `PyLong_AsLong` for a `size_t` and a
            # `uint32_t`, so a value past LONG_MAX was refused here and
            # accepted by the type's own format char.
            ctype = f["type"]
            meta = _number_meta(ctype, _row(module, "source.fields", n))
            to_py = meta["to_py"](acc)
            parse = scalar_parse_c(
                ctype, "value", "_v", "return -1;", label=n, meta=meta
            )
            getset_fns.append(f"""{
                _source_getter_c(tname, obj, f, f"    return {to_py};")
            }
static int
{tname}_set_{n}({obj} *self, PyObject *value, void *closure)
{{
    (void)closure;
{parse}{_store_c(f, f"self->src.{n}", "&self->src", "_v", struct, chk, _gd)}
    return 0;
}}""")
            getset_rows.append(
                f'    {{"{n}", (getter){tname}_get_{n}, '
                f"(setter){tname}_set_{n}, {_field_doc_c(f)}, NULL}},"
            )

    # fs getset (always present). gh-2747: its read goes through the row's
    # `get_fn` (`[module.X.source] fs_get_fn`) when one is named, handed
    # the stored rate; the setter, `tp_init` and `bridge_fn` keep the
    # stored member.
    fs_acc = _read_acc(fs_row, "self->fs", "&self->src", "self->fs")
    follows_clear = _fs_follows_c(
        cfg, module, "    self->_jm_fs_follows = 0;\n"
    )
    getset_fns.append(f"""static PyObject *
{tname}_get_fs({obj} *self, void *closure)
{{
    (void)closure;
    return PyFloat_FromDouble({fs_acc});
}}
static int
{tname}_set_fs({obj} *self, PyObject *value, void *closure)
{{
    (void)closure;
    double _v = PyFloat_AsDouble(value);
    if (PyErr_Occurred()) return -1;
{_gen_wait_c() if _gd else ""}    self->fs = _v;
{follows_clear}{_gen_drop_c(_gd) if _gd else ""}    return 0;
}}""")
    getset_rows.append(
        f'    {{"fs", (getter){tname}_get_fs, (setter){tname}_set_fs, '
        f"{_field_doc_c(fs_row)}, NULL}},"
    )

    # Feature 6 — computed (derived) read-only properties: a value computed in C
    # from the struct by a project straight-C fn (no CPython), so it never goes
    # stale when its inputs are mutated. Generic; opt-in via
    # [[module.X.source.computed]]. Read-only (NULL setter).
    for c in _source_computed(cfg, module):
        n, ct = c["name"], c["type"]
        # gh-2035: by the declared type. A `bool` read back as an `int` and
        # a complex as its real part, through `long`.
        to_py = _number_meta(ct, _row(module, "source.computed", n))["to_py"](
            f"{c['fn']}(&self->src)"
        )
        # gh-1499: this pasted the `doc` raw, so a two-line one was an
        # unterminated C string and the module did not compile.
        doc_c = authored_c_doc(str(c.get("doc") or ""))
        getset_fns.append(f"""static PyObject *
{tname}_get_{n}({obj} *self, void *closure)
{{
    (void)closure;
    return {to_py};
}}""")
        getset_rows.append(
            f'    {{"{n}", (getter){tname}_get_{n}, NULL, {doc_c}, NULL}},'
        )

    parts.append("\n".join(getset_fns))
    parts.append(f"""
static PyGetSetDef {tname}_getset[] = {{
{chr(10).join(getset_rows)}
    {{NULL, NULL, NULL, NULL, NULL}}
}};
""")

    # Standalone generation methods (steps/step/reset) — emitted only when the
    # source declares a composed generator. Each lazily builds the generator via
    # the project's straight-C bridge_fn, then delegates; the handle is cached on
    # the instance (freed in dealloc).
    # gh-2908: a hand-written method may name this type too, so the table
    # is written for a generating source or for a row naming it.
    extra_rows = _extra_method_rows(cfg, module, tname)

    def _table(rows: str) -> str:
        return (
            f"\nstatic PyMethodDef {tname}_methods[] = {{\n"
            f"{rows}{extra_rows}    {{NULL, NULL, 0, NULL}}\n}};\n"
        )

    tp_methods_slot = ""
    if gen:
        out_t = gen["output_type"]
        # gh-2259: the generator's own methods the source names, bound by
        # the generator's emitter against the generator built just below.
        dlg = _source_delegated(cfg, module)
        dlg_c = "".join(
            f"\n{dlg[k]}\n"
            for k in ("enum_tables", "extra_methods_c")
            if dlg.get(k)
        )
        parts.append(
            f"""/* Lazily build the composed generator from this source's config. */
static int
{tname}_ensure_gen({obj} *self)
{{
    if (!self->_gen) {{
        self->_gen = {gen["bridge_fn"]}(&self->src, self->fs);
        if (!self->_gen) {{
{_bridge_refusal_c(gen)}            return -1;
        }}
    }}
    return 0;
}}

static PyObject *
{tname}_steps({obj} *self, PyObject *args)
{{
    Py_ssize_t n;
    if (!PyArg_ParseTuple(args, "n", &n))
        return NULL;
    if (n < 0) {{
        PyErr_SetString(PyExc_ValueError, "n must be >= 0");
        return NULL;
    }}
    if ({tname}_ensure_gen(self) < 0)
        return NULL;
    npy_intp dims[1] = {{ n }};
    PyObject *arr = PyArray_SimpleNew(1, dims, NPY_COMPLEX64);
    if (!arr)
        return NULL;
    {out_t} *out = ({out_t} *)PyArray_DATA((PyArrayObject *)arr);
{_inflight.region("self", f"    {gen['steps_fn']}(self->_gen, out, (size_t)n);" + chr(10), release="Py_DECREF(arr);")}    return arr;
}}

static PyObject *
{tname}_step({obj} *self, PyObject *Py_UNUSED(ignored))
{{
    if ({tname}_ensure_gen(self) < 0)
        return NULL;
    {out_t} y = {gen["step_fn"]}(self->_gen);
    return PyComplex_FromDoubles(crealf(y), cimagf(y));
}}

static PyObject *
{tname}_reset({obj} *self, PyObject *Py_UNUSED(ignored))
{{
    if (self->_gen)
        {gen["reset_fn"]}(self->_gen);
    Py_RETURN_NONE;
}}
{dlg_c}"""
            + _table(
                f"{_source_gen_method_rows(tname, gen)}\n"
                f"{dlg.get('extra_methods_pymethoddef', '')}"
            )
        )
    elif extra_rows:
        parts.append(_table(""))
    if gen or extra_rows:
        tp_methods_slot = f"\n    .tp_methods   = {tname}_methods,"

    parts.append(f"""static PyTypeObject {type_obj} = {{
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name      = "{dotted}",
    .tp_basicsize = sizeof({obj}),
    .tp_flags     = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE,
    .tp_new       = PyType_GenericNew,
    .tp_init      = (initproc){tname}_init,
    .tp_dealloc   = (destructor){tname}_dealloc,
    .tp_getset    = {tname}_getset,{tp_methods_slot}
    .tp_doc       = PyDoc_STR(
        {_tp_doc_c(cfg, module, tname)}),
}};
""")

    # factories: preset the discriminant enum field, forward the rest.
    oo = C.composer_oo(cfg, module)
    disc = oo.get("discriminant")
    factories = oo.get("factories", [])
    if disc and factories:
        parts.append(f"""/* Factory shared body: inject {{{disc}: <name>}} into kwds, call the type. */
static PyObject *
_{tname}_factory(const char *kind, PyObject *args, PyObject *kwds)
{{
    PyObject *k = kwds ? PyDict_Copy(kwds) : PyDict_New();
    if (!k) return NULL;
    PyObject *v = PyUnicode_FromString(kind);
    if (!v || PyDict_SetItemString(k, "{disc}", v) < 0) {{
        Py_XDECREF(v);
        Py_DECREF(k);
        return NULL;
    }}
    Py_DECREF(v);
    PyObject *r = PyObject_Call((PyObject *)&{type_obj}, args, k);
    Py_DECREF(k);
    return r;
}}
""")
        for fac in factories:
            parts.append(f"""static PyObject *
_factory_{fac}(PyObject *mod, PyObject *args, PyObject *kwds)
{{
    (void)mod;
    return _{tname}_factory("{fac}", args, kwds);
}}
""")

    # gh-1863: every caller -- a bytes field's init and setter, a host
    # coercer's hand-off -- is in this text, so it decides.
    return _drop_uncalled("\n".join(parts), attach_bytes_c, "_attach_bytes")


def factory_errors(cfg: dict) -> "list[str]":
    """Composer factories with no discriminant to preset.

    gh-2908. A factory sets ``[module.X.oo] discriminant`` to its own name,
    so without one jm wrote the module table's row for a function it never
    defined and the extension did not compile (``'_factory_a' undeclared``).

    >>> factory_errors({"module": {"m": {"kind": "composer",
    ...     "oo": {"factories": ["tone"]}}}})[0][:56]
    '[module.m.oo] declares factories but no discriminant: a '
    >>> factory_errors({"module": {"m": {"kind": "composer"}}})
    []
    """
    errors = []
    for mod in C.modules(cfg):
        if not C.is_composer_module(cfg, mod):
            continue
        oo = C.composer_oo(cfg, mod)
        if oo.get("factories") and not oo.get("discriminant"):
            errors.append(
                f"[module.{mod}.oo] declares factories but no discriminant:"
                " a factory presets the source field `discriminant` names"
                " to its own name. Name that field, or drop factories."
            )
    return errors


def factory_method_rows(cfg: dict, module: str) -> list[str]:
    """PyMethodDef rows for the source factories (for the module table)."""
    oo = C.composer_oo(cfg, module)
    src_t = C.composer_source(cfg, module)["type_name"]
    rows = []
    for fac in oo.get("factories", []):
        rows.append(
            f'    {{"{fac}", (PyCFunction)(void (*)(void))_factory_{fac}, '
            f"METH_VARARGS | METH_KEYWORDS,\n"
            f"     {_ml_doc_c(cfg, module, fac, f'{fac}(**kw) -> {src_t}')}}},"
        )
    return rows


# ── segment type (e.g. Segment) ──────────────────────────────────────────────


def _segment_fields(cfg: dict, module: str) -> list[dict]:
    tbl = C.composer_segment(cfg, module)
    for f in tbl.get("fields", []):
        # gh-1711: an owned pointer is a SOURCE field. A segment is built
        # from Python-side data and copied into the backing array with no
        # ownership of its own, so none of the four faces exists here; left
        # unrefused, the keys would be read by nobody and the member bound
        # to nothing.
        wrote = [k for k in _keys.COMPOSER_OWNED_PTR_KEYS if is_set(f, k)]
        if wrote:
            raise ValueError(
                f"composer segment field '{f.get('name', '<unnamed>')}': "
                f"`{'`, `'.join(wrote)}` declares an owned pointer, which "
                f"only a source field can be (gh-1711). Move the field to "
                f"[[module.{module}.source.fields]]."
            )
    return _annotate_ranged(list(tbl.get("fields", [])), _ranged_map(tbl))


def _segment_flat_fields(cfg: dict, module: str) -> list[dict]:
    """Source fields a single-source ``Segment`` exposes inline (feature 4).

    When ``[module.X.segment] flat_sources = true``, a Segment built from one
    source proxies that source's fields as read-only attributes
    (``segment.freq`` → ``segment.sources[0].freq``) — the flat single-source
    view that lets a project drop a hand-written ``__getattr__`` fallback.
    Generic over any composer: the names come from ``source.fields``. A name
    that collides with a segment-level getset (``sources`` or a segment scalar)
    is skipped so the segment's own attribute always wins. Returns ``[]`` when
    the segment does not opt in."""
    if not truthy(C.composer_segment(cfg, module).get("flat_sources")):
        return []
    taken = {"sources"} | {f["name"] for f in _segment_fields(cfg, module)}
    return [
        f
        for f in C.composer_source(cfg, module).get("fields", [])
        if f["name"] not in taken
    ]


def render_segment_type(cfg: dict, module: str) -> str:
    """Emit the ``Segment`` ``PyTypeObject``: segment-level scalars (fs /
    num_samples / off_samples) plus a Python list of source objects.

    Two faces, matching compose.py: the inline single-source constructor
    (``Segment(type="tone", num_samples=…)`` — forwards the source fields to the
    source type, builds it at the segment's ``fs`` (gh-2725) and wraps the
    one result) and the multi-source ``sum``
    classmethod (``Segment.sum(*sources, num_samples=…)``). The backing
    ``wfm_segment_t[]`` is built later by the Composer; the type itself is pure
    Python-side data, so it needs no backing struct."""
    seg = C.composer_segment(cfg, module)
    tname = seg["type_name"]  # e.g. "Segment"
    src_tname = C.composer_source(cfg, module)["type_name"]  # e.g. "Synth"
    fields = _segment_fields(cfg, module)
    pkg = C.project_name(cfg)
    pkg_path = C.module_package_resolved(cfg, module)
    dotted = f"{pkg}.{pkg_path.replace('/', '.')}.{tname}"

    obj = f"{tname}Object"
    type_obj = f"{tname}Type"
    src_type_obj = f"{src_tname}Type"
    # The Timeline type `add` sequences into; declared (and defined) after
    # Segment, so it is forward-declared here.
    tl_tname = C.composer_timeline(cfg, module).get("type_name")

    # Ranged segment fields (e.g. off_samples) carry a <name>_hi companion and
    # share one `ranged` bitmask — mirroring the backing wfm_segment_t — so a
    # (lo, hi) draw survives into the built struct and back through from_json.
    ranged_fields = [f for f in fields if f.get("_ranged")]
    members = "".join(f"    {f['type']} {f['name']};\n" for f in fields)
    if ranged_fields:
        members += "    unsigned ranged;\n"
        members += "".join(
            f"    {f['type']} {f['name']}_hi;\n" for f in ranged_fields
        )
    parts: list[str] = []
    # Forward declaration — the `sum` classmethod (emitted before the type
    # definition) allocates via the type object.
    parts.append(f"static PyTypeObject {type_obj};\n")
    if tl_tname:
        parts.append(f"static PyTypeObject {tl_tname}Type;\n")
    parts.append(f"""typedef struct {{
    PyObject_HEAD
    PyObject *sources;   /* list of {src_tname}, length >= 1 */
{members}}} {obj};
""")

    parts.append(_segment_sources_c(cfg, module))

    parts.append(f"""static void
{tname}_dealloc({obj} *self)
{{
    Py_XDECREF(self->sources);
    Py_TYPE(self)->tp_free((PyObject *)self);
}}

/* gh-2750: the type is a base type, so `__new__` alone (or a subclass whose
   `__init__` skips ours) hands out an object nothing initialised. Its
   `sources` is the empty list from here, never NULL, so no reader guards
   it; `tp_init` and `sum` replace it. */
static PyObject *
{tname}_new(PyTypeObject *type, PyObject *args, PyObject *kwds)
{{
    (void)args;
    (void)kwds;
    {obj} *self = ({obj} *)type->tp_alloc(type, 0);
    if (!self)
        return NULL;
    self->sources = PyList_New(0);
    if (!self->sources) {{
        Py_DECREF(self);
        return NULL;
    }}
    return (PyObject *)self;
}}
""")

    # defaults applied before extraction. An enum default is a string in
    # the manifest ("auto"); the struct member is the SSOT int, so map it
    # at codegen time (gh-460 — segment fields can be enums, like source
    # fields always could).
    enums = C.enums(cfg)

    def _default(f):
        if _field_is_enum(f):
            return _enumc.default_c(f["enum"], f.get("default", ""), enums)
        if f.get("default") not in (None, ""):
            return f["default"]
        return "0"

    def _members(at: str) -> "list[str]":
        """Every scalar member the segment object carries, spelled at
        *at* (``self->`` or the init's copy ``_jm_copy.``)."""
        return (
            [f"{at}{f['name']}" for f in fields]
            + ([f"{at}ranged"] if ranged_fields else [])
            + [f"{at}{f['name']}_hi" for f in ranged_fields]
        )

    def _set_defaults(at: str) -> str:
        return "\n".join(
            [f"    {at}{f['name']} = {_default(f)};" for f in fields]
            + ([f"    {at}ranged = 0;"] if ranged_fields else [])
            + [f"    {at}{f['name']}_hi = 0;" for f in ranged_fields]
        )

    set_defaults = _set_defaults("self->")

    # extract a segment field from a kwargs dict; *delete* (init) or leave
    # (sum). Shared body emitted as a macro-free inline block per field. A
    # ranged field accepts a scalar or a (lo, hi) pair (→ ranged bit + _hi).
    def _extract_block(f, *, delete: bool, at: str = "self->"):
        n, ct = f["name"], f["type"]
        dele = (
            f'        if (PyDict_DelItemString(kw, "{n}") < 0) goto fail;\n'
            if delete
            else ""
        )
        if _field_is_enum(f):
            e = f["enum"]
            body = (
                "            const char *_s = PyUnicode_AsUTF8(_o);\n"
                "            if (!_s) goto fail;\n"
                + _enumc.validate_c(
                    n,
                    e,
                    C.enums(cfg),
                    src="_s",
                    result="_i",
                    fail="goto fail;",
                    indent="            ",
                )
                + "\n"
                f"            {at}{n} = _i;\n"
            )
        elif f.get("_ranged"):
            # gh-2224: each bound by the field's own type row.
            body = _range_parse_c(
                f,
                _number_meta(ct, _row(module, "segment.fields", n)),
                "_o",
                f"{at}{n}",
                f"{at}ranged",
                "goto fail;",
                indent=" " * 12,
            )
        else:
            # gh-2035: by the declared type, the setter's conversion below.
            body = (
                scalar_parse_c(
                    ct,
                    "_o",
                    "_v",
                    "goto fail;",
                    label=n,
                    meta=_number_meta(ct, _row(module, "segment.fields", n)),
                    indent=" " * 12,
                )
                + f"            {at}{n} = _v;\n"
            )
        return (
            f'    {{\n        PyObject *_o = PyDict_GetItemString(kw, "{n}");\n'
            f"        if (_o) {{\n"
            f"{body}"
            f"{dele}        }}\n    }}"
        )

    # gh-2864: `__init__` parses every scalar into `seg_copy`, a copy, and
    # commits it only once the source it wraps has been built, so a refused
    # re-`__init__` (a bad scalar, or the source type refusing its fields)
    # leaves a live segment as it was. gh-2878: its name is `_jm_`-reserved,
    # because each field's parse block below opens a scope of its own (an
    # enum's declares `const char *_s`), and a copy those can name is
    # shadowed: the field's store then writes into the block's local.
    seg_copy = "_jm_copy"
    init_extracts = "\n".join(
        _extract_block(f, delete=True, at=f"{seg_copy}.") for f in fields
    )
    sum_extracts = "\n".join(_extract_block(f, delete=False) for f in fields)

    # gh-2264: the `fail:` tail exists only for a field's parse to jump to.
    # A segment with no fields has no `goto fail`, and an unreached label is
    # -Wunused-label, which a -Werror build of glue `jm apply` regenerates
    # cannot fix -- so each function carries the tail only when its own
    # extraction code can reach it.
    def _fail_tail(extracts: str, release: str, ret: str) -> str:
        if "goto fail;" not in extracts:
            return ""
        return f"fail:\n    {release}\n    return {ret};\n"

    init_fail = _fail_tail(init_extracts, "Py_DECREF(kw);", "-1")
    sum_fail = _fail_tail(sum_extracts, "Py_DECREF(self);", "NULL")

    # gh-2725: the source the inline face builds is this segment's, so it is
    # built at the segment's rate -- given or defaulted. Every other way a
    # Segment gets its sources agrees: the composer's read-back sets each
    # rebuilt source's `fs` to its segment's (`_segments_to_list`). Before
    # this the keyword was consumed as the segment's and the source kept the
    # source type's default, so a read through `seg.sources[0]` resolved at
    # a rate no segment had. Afterwards the two are separate objects: a
    # later `seg.fs = x` moves the segment only, as `Segment.sum` never
    # touches the sources it is handed.
    # A positional `fs` (the source type's trailing argument, after every
    # source field) is left in `args` by the keyword-only extraction, so the
    # forward would give it twice: then the source is built at THAT rate and
    # the segment reads it back, and naming it both ways is refused.
    seg_fs_row = next((f for f in fields if f["name"] == "fs"), None)
    n_src = len(_source_fields(cfg, module))
    fwd_fs = (
        "    int _fs_pos = args && PyTuple_GET_SIZE(args) > "
        f"{n_src};\n"
        '    if (_fs_pos && kwds && PyDict_GetItemString(kwds, "fs")) {\n'
        "        PyErr_SetString(PyExc_TypeError,\n"
        f'                        "{tname}() got fs by position and '
        'keyword");\n'
        "        Py_DECREF(kw);\n"
        "        return -1;\n"
        "    }\n"
        "    if (!_fs_pos) {\n"
        f"        PyObject *_fs = PyFloat_FromDouble((double){seg_copy}.fs);\n"
        '        int _r = _fs ? PyDict_SetItemString(kw, "fs", _fs) : -1;\n'
        "        Py_XDECREF(_fs);\n"
        "        if (_r < 0) {\n"
        "            Py_DECREF(kw);\n"
        "            return -1;\n"
        "        }\n"
        "    }\n"
        if seg_fs_row
        else ""
    )
    fs_back = (
        "    if (_fs_pos)\n"
        f"        {seg_copy}.fs = ({seg_fs_row['type']})"
        f"(({src_tname}Object *)one)->fs;\n"
        if seg_fs_row
        else ""
    )

    # gh-2864: the copy the scalars are parsed into (only its scalar
    # members are used), and its commit once the source is built.
    # A segment with no fields has no copy to make (-Wunused-variable).
    init_defaults = (
        f"    {obj} {seg_copy};\n" + _set_defaults(f"{seg_copy}.")
        if fields
        else ""
    )
    init_commit = "".join(
        f"    {d} = {c};\n"
        for d, c in zip(_members("self->"), _members(f"{seg_copy}."))
    )
    # gh-3119: the rate was given to the segment, so its source follows it.
    fs_follows = _fs_follows_c(
        cfg, module, f"    (({src_tname}Object *)one)->_jm_fs_follows = 1;\n"
    )
    # tp_init — single-source inline: forward leftover args/kwds to the source
    # type, wrap the one source.
    parts.append(f"""static int
{tname}_init({obj} *self, PyObject *args, PyObject *kwds)
{{
{init_defaults}
    PyObject *kw = kwds ? PyDict_Copy(kwds) : PyDict_New();
    if (!kw)
        return -1;
{init_extracts}
{fwd_fs}    PyObject *one = PyObject_Call((PyObject *)&{src_type_obj}, args, kw);
    Py_DECREF(kw);
    if (!one)
        return -1;
{fs_back}{fs_follows}    PyObject *list = PyList_New(1);
    if (!list) {{
        Py_DECREF(one);
        return -1;
    }}
    PyList_SET_ITEM(list, 0, one); /* steals */
{init_commit}    Py_XSETREF(self->sources, list);
    return 0;
{init_fail}}}
""")

    # sum classmethod — *sources positional + segment kwargs.
    parts.append(f"""static PyObject *
{tname}_sum(PyObject *cls, PyObject *args, PyObject *kwds)
{{
    (void)cls;
    Py_ssize_t nsrc = PyTuple_GET_SIZE(args);
    if (nsrc < 1) {{
        PyErr_SetString(PyExc_ValueError,
                        "{tname}.sum needs at least one source");
        return NULL;
    }}
    PyObject *list = PyList_New(nsrc);
    if (!list)
        return NULL;
    for (Py_ssize_t i = 0; i < nsrc; i++) {{
        PyObject *it = PyTuple_GET_ITEM(args, i);
        if (!PyObject_TypeCheck(it, &{src_type_obj})) {{
            PyErr_SetString(PyExc_TypeError,
                            "{tname}.sum sources must be {src_tname}");
            Py_DECREF(list);
            return NULL;
        }}
        Py_INCREF(it);
        PyList_SET_ITEM(list, i, it);
    }}
    {obj} *self = ({obj} *){type_obj}.tp_alloc(&{type_obj}, 0);
    if (!self) {{
        Py_DECREF(list);
        return NULL;
    }}
    self->sources = list;
{set_defaults}
    PyObject *kw = kwds; /* borrowed; read-only */
    if (kw) {{
{sum_extracts}
    }}
    return (PyObject *)self;
{sum_fail}}}
""")

    # getsets: sources (read-only) + each segment scalar.
    getset_fns = [
        f"""static PyObject *
{tname}_get_sources({obj} *self, void *closure)
{{
    (void)closure;
    Py_INCREF(self->sources);
    return self->sources;
}}"""
    ]
    getset_rows = [
        f'    {{"sources", (getter){tname}_get_sources, NULL, NULL, NULL}},'
    ]
    # gh-2710: a field naming `get_fn` is read through the project's C, which
    # takes the segment struct -- so its getter builds one from this object's
    # scalars and hands it the segment's own `fs`. gh-2747: and from its
    # sources, through the one conversion the Composer reads them by
    # (`_segment_sources_c`), so a resolver whose answer depends on them --
    # doppler's `ofdm` makes a segment's `fs` the channel bandwidth -- can
    # give it. The resolver is called into `_gv` and the transient array
    # freed before anything returns; a non-source element or OOM raises.
    _snap_copy = _segment_copy_c(fields, "_jm_seg.", "self->", " " * 4)
    _sources_fn = _segment_sources_fn(cfg, module)
    _src_struct = C.composer_source(cfg, module)["struct"]
    _sources_member = seg.get("sources_member", "sources")
    _count_member = seg.get("count_member", "n_sources")

    def _snap_build(fail: str) -> str:
        # The segment as its struct, sources and all; *fail* on a foreign
        # source or OOM. The caller frees `_srcs`.
        return (
            f"    {seg['struct']} _jm_seg;\n"
            "    memset(&_jm_seg, 0, sizeof _jm_seg);\n"
            f"{_snap_copy}\n"
            "    size_t _ns;\n"
            f"    {_src_struct} *_srcs = {_sources_fn}(self->sources, &_ns);\n"
            "    if (!_srcs)\n"
            f"        {fail}\n"
            f"    _jm_seg.{_sources_member} = _srcs;\n"
            f"    _jm_seg.{_count_member} = _ns;\n"
        )

    def _snapshot(f: dict) -> str:
        if not get_fn(f):
            return ""
        return (
            _snap_build("return NULL;") + f"    {f['type']} _gv = "
            f"{_read_acc(f, '', '&_jm_seg', 'self->fs')};\n"
            "    free(_srcs);\n"
        )

    # gh-2753: a field naming `set_fn` is written through the project's C,
    # which takes the segment struct. A Segment holds its scalars as
    # `self-><name>`, not in a struct, so the setter builds the same
    # snapshot a `get_fn` read does (scalars and sources, one spelling:
    # `_segment_copy_c` and `_segment_sources_c`), hands it to `set_fn`,
    # and on NULL copies every scalar back -- the field and any sibling the
    # function fixed -- through `_segment_copy_c` the other way round. On a
    # sentence nothing is copied back, so the Segment is untouched whatever
    # the function did to the snapshot. The sources in the snapshot are a
    # transient shallow copy: a write to a source's scalar is discarded, but
    # its `bytes` and owned-pointer members alias the live source's buffers,
    # so `set_fn` must not write through or free them.
    _copy_back = _segment_copy_c(fields, "self->", "_jm_seg.", " " * 4)

    def _seg_store(f: dict, value: str) -> str:
        fn = set_fn(f)
        if not fn:
            return f"    self->{f['name']} = {value};"
        return (
            _snap_build("return -1;")
            + f"    const char *_why = {fn}(&_jm_seg, {value});\n"
            "    free(_srcs);\n"
            "    if (_why) {\n"
            "        PyErr_SetString(PyExc_ValueError, _why);\n"
            "        return -1;\n"
            "    }\n"
            f"{_copy_back}"
        )

    for f in fields:
        n, ct = f["name"], f["type"]
        # gh-2753: refused on a ranged field, as at load
        set_fn(f, module, "segment")
        snap = _snapshot(f)
        acc = "_gv" if snap else f"self->{n}"
        if f.get("_ranged"):
            # scalar, or (lo, hi) when the field's ranged bit is set; each
            # bound by the field's own type row (gh-2224: this built the pair
            # through Py_ssize_t, so a `double` pair read back truncated).
            flag = f["_ranged"]
            meta = _number_meta(ct, _row(module, "segment.fields", n))
            dst = f"self->{n}"
            pair = _range_return_c(meta, dst)
            parse = _range_parse_c(
                f, meta, "value", dst, "self->ranged", "return -1;"
            )
            getset_fns.append(f"""static PyObject *
{tname}_get_{n}({obj} *self, void *closure)
{{
    (void)closure;
    if (self->ranged & {flag})
{pair}
{snap}    return {meta["to_py"](acc)};
}}
static int
{tname}_set_{n}({obj} *self, PyObject *value, void *closure)
{{
    (void)closure;
{parse}    return 0;
}}""")
            getset_rows.append(
                f'    {{"{n}", (getter){tname}_get_{n}, '
                f"(setter){tname}_set_{n}, {_field_doc_c(f)}, NULL}},"
            )
            continue
        if _field_is_enum(f):
            e = f["enum"]
            # gh-1026: the shared refusal, so a property setter and a
            # constructor argument for the same enum say the same thing.
            _enum_set = _enumc.validate_c(
                n,
                e,
                C.enums(cfg),
                src="s",
                result="_i",
                fail="return -1;",
            )
            # gh-1450: checked, and searched when the enum binds C
            # constants -- this indexed the table blind.
            _dec = _enumc.decode_c(n, e, acc, C.enums(cfg))
            getset_fns.append(f"""static PyObject *
{tname}_get_{n}({obj} *self, void *closure)
{{
    (void)closure;
{snap}{_dec}
}}
static int
{tname}_set_{n}({obj} *self, PyObject *value, void *closure)
{{
    (void)closure;
    const char *s = PyUnicode_AsUTF8(value);
    if (!s) return -1;
{_enum_set}
{_seg_store(f, "_i")}
    return 0;
}}""")
            getset_rows.append(
                f'    {{"{n}", (getter){tname}_get_{n}, '
                f"(setter){tname}_set_{n}, {_field_doc_c(f)}, NULL}},"
            )
            continue
        # gh-2035: both ways by the declared type. A `bool` read back as an
        # `int`, and a complex parsed through `PyLong_AsLong`.
        meta = _number_meta(ct, _row(module, "segment.fields", n))
        to_py = meta["to_py"](acc)
        parse = scalar_parse_c(
            ct, "value", "_v", "return -1;", label=n, meta=meta
        )
        getset_fns.append(f"""static PyObject *
{tname}_get_{n}({obj} *self, void *closure)
{{
    (void)closure;
{snap}    return {to_py};
}}
static int
{tname}_set_{n}({obj} *self, PyObject *value, void *closure)
{{
    (void)closure;
{parse}{_seg_store(f, "_v")}
    return 0;
}}""")
        getset_rows.append(
            f'    {{"{n}", (getter){tname}_get_{n}, '
            f"(setter){tname}_set_{n}, {_field_doc_c(f)}, NULL}},"
        )

    # Feature 4 — flat single-source accessors: a segment built from exactly one
    # source proxies that source's fields as read-only attributes
    # (segment.freq → segment.sources[0].freq), so a project drops a
    # hand-written __getattr__ fallback. Generic — the names come from
    # source.fields and each getter delegates to the source's own getset (so an
    # enum field still reads as a string). A multi-source segment has no single
    # waveform to flatten, so the getter raises AttributeError there.
    #
    # gh-2717: a field naming `get_fn` reads at a rate, and the segment's is
    # its own `fs` field. Delegating read it at the inner source's `fs`,
    # which a `sum` source keeps as its own and which a later `seg.fs = x`
    # does not move (gh-2725) -- so its getter calls the source's `_read_`
    # with the segment's rate. Without a segment `fs` the source's own is
    # the rate.
    seg_fs = "fs" in {f["name"] for f in fields}
    for f in _segment_flat_fields(cfg, module):
        n = f["name"]
        # `sources` is the live list its getter returns, so slot 0 may hold
        # anything a caller assigned: the cast is behind a type check, and
        # a foreign object reads by attribute as every other field does.
        attr = f'return PyObject_GetAttrString(_it, "{n}");'
        read = (
            f"if (PyObject_TypeCheck(_it, &{src_type_obj}))\n"
            f"        return {src_tname}_read_{n}(({src_tname}Object *)_it,"
            f" self->fs);\n    {attr}"
            if get_fn(f) and seg_fs
            else attr
        )
        getset_fns.append(f"""static PyObject *
{tname}_flat_{n}({obj} *self, void *closure)
{{
    (void)closure;
    if (PyList_GET_SIZE(self->sources) != 1) {{
        PyErr_SetString(PyExc_AttributeError,
                        "{n} is only on a single-source {tname}");
        return NULL;
    }}
    PyObject *_it = PyList_GET_ITEM(self->sources, 0);
    {read}
}}""")
        getset_rows.append(
            f'    {{"{n}", (getter){tname}_flat_{n}, NULL, '
            f"{_field_doc_c(f)}, NULL}},"
        )

    parts.append("\n".join(getset_fns))

    # add(*others) -> Timeline — the time-sequence counterpart of sum (which
    # mixes sources at the same time). Only emitted when the module declares a
    # timeline type.
    add_fn = ""
    add_row = ""
    if tl_tname:
        add_fn = f"""
static PyObject *
{tname}_add({obj} *self, PyObject *args)
{{
    Py_ssize_t n = PyTuple_GET_SIZE(args);
    PyObject *list = PyList_New(n + 1);
    if (!list)
        return NULL;
    Py_INCREF(self);
    PyList_SET_ITEM(list, 0, (PyObject *)self);
    for (Py_ssize_t i = 0; i < n; i++) {{
        PyObject *it = PyTuple_GET_ITEM(args, i);
        Py_INCREF(it);
        PyList_SET_ITEM(list, i + 1, it);
    }}
    PyObject *tl =
        PyObject_CallFunctionObjArgs((PyObject *)&{tl_tname}Type, list, NULL);
    Py_DECREF(list);
    return tl;
}}
"""
        add_row = (
            f'    {{"add", (PyCFunction){tname}_add, METH_VARARGS,\n'
            f"     {_ml_doc_c(cfg, module, f'{tname}.add', f'add(*others) -> {tl_tname}')}}},\n"
        )
    parts.append(add_fn)
    parts.append(f"""
static PyGetSetDef {tname}_getset[] = {{
{chr(10).join(getset_rows)}
    {{NULL, NULL, NULL, NULL, NULL}}
}};

static PyMethodDef {tname}_methods[] = {{
    {{"sum", (PyCFunction)(void (*)(void)){tname}_sum,
     METH_VARARGS | METH_KEYWORDS | METH_CLASS,
     {_ml_doc_c(cfg, module, f"{tname}.sum", f"sum(*sources, **segment_fields) -> {tname}")}}},
{add_row}{_extra_method_rows(cfg, module, tname)}    {{NULL, NULL, 0, NULL}}
}};
""")

    parts.append(f"""static PyTypeObject {type_obj} = {{
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name      = "{dotted}",
    .tp_basicsize = sizeof({obj}),
    .tp_flags     = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE,
    .tp_new       = {tname}_new,
    .tp_init      = (initproc){tname}_init,
    .tp_dealloc   = (destructor){tname}_dealloc,
    .tp_getset    = {tname}_getset,
    .tp_methods   = {tname}_methods,
    .tp_doc       = PyDoc_STR(
        {_tp_doc_c(cfg, module, tname)}),
}};
""")
    return "\n".join(parts)


# ── timeline type (e.g. Timeline) ────────────────────────────────────────────


def render_timeline_type(cfg: dict, module: str) -> str:
    """Emit the ``Timeline`` ``PyTypeObject``: an ordered, iterable run of
    segments played back-to-back. A thin sequence wrapper (``add`` / iter /
    ``len`` / subscript) — the fluent face of the segment list the Composer
    already sequences."""
    tl = C.composer_timeline(cfg, module)
    tname = tl.get("type_name", "Timeline")
    pkg = C.project_name(cfg)
    pkg_path = C.module_package_resolved(cfg, module)
    dotted = f"{pkg}.{pkg_path.replace('/', '.')}.{tname}"
    obj = f"{tname}Object"
    type_obj = f"{tname}Type"

    return f"""typedef struct {{
    PyObject_HEAD
    PyObject *segments;   /* a Python list */
}} {obj};

static void
{tname}_dealloc({obj} *self)
{{
    Py_XDECREF(self->segments);
    Py_TYPE(self)->tp_free((PyObject *)self);
}}

/* gh-2750: `segments` is the empty list from `__new__` on, as a Segment's
   `sources` is, so an un-initialised timeline reads as empty. */
static PyObject *
{tname}_new(PyTypeObject *type, PyObject *args, PyObject *kwds)
{{
    (void)args;
    (void)kwds;
    {obj} *self = ({obj} *)type->tp_alloc(type, 0);
    if (!self)
        return NULL;
    self->segments = PyList_New(0);
    if (!self->segments) {{
        Py_DECREF(self);
        return NULL;
    }}
    return (PyObject *)self;
}}

static int
{tname}_init({obj} *self, PyObject *args, PyObject *kwds)
{{
    static char *kwlist[] = {{"segments", NULL}};
    PyObject *seq;
    if (!PyArg_ParseTupleAndKeywords(args, kwds, "O", kwlist, &seq))
        return -1;
    PyObject *list = PySequence_List(seq); /* copies; accepts any iterable */
    if (!list)
        return -1;
    Py_XSETREF(self->segments, list);
    return 0;
}}

static PyObject *
{tname}_add({obj} *self, PyObject *args)
{{
    Py_ssize_t n = PyTuple_GET_SIZE(args);
    for (Py_ssize_t i = 0; i < n; i++)
        if (PyList_Append(self->segments, PyTuple_GET_ITEM(args, i)) < 0)
            return NULL;
    Py_INCREF(self);
    return (PyObject *)self;
}}

static PyObject *
{tname}_get_segments({obj} *self, void *closure)
{{
    (void)closure;
    Py_INCREF(self->segments);
    return self->segments;
}}

static Py_ssize_t
{tname}_length({obj} *self)
{{
    return PyList_GET_SIZE(self->segments);
}}

static PyObject *
{tname}_subscript({obj} *self, PyObject *key)
{{
    return PyObject_GetItem(self->segments, key);
}}

static PyObject *
{tname}_iter({obj} *self)
{{
    return PyObject_GetIter(self->segments);
}}

static PyMappingMethods {tname}_as_mapping = {{
    .mp_length    = (lenfunc){tname}_length,
    .mp_subscript = (binaryfunc){tname}_subscript,
}};

static PyGetSetDef {tname}_getset[] = {{
    {{"segments", (getter){tname}_get_segments, NULL, NULL, NULL}},
    {{NULL, NULL, NULL, NULL, NULL}}
}};

static PyMethodDef {tname}_methods[] = {{
    {{"add", (PyCFunction){tname}_add, METH_VARARGS,
     {_ml_doc_c(cfg, module, f"{tname}.add", f"add(*segments) -> {tname}")}}},
{_extra_method_rows(cfg, module, tname)}    {{NULL, NULL, 0, NULL}}
}};

static PyTypeObject {type_obj} = {{
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name      = "{dotted}",
    .tp_basicsize = sizeof({obj}),
    .tp_flags     = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE,
    .tp_new       = {tname}_new,
    .tp_init      = (initproc){tname}_init,
    .tp_dealloc   = (destructor){tname}_dealloc,
    .tp_iter      = (getiterfunc){tname}_iter,
    .tp_as_mapping = &{tname}_as_mapping,
    .tp_getset    = {tname}_getset,
    .tp_methods   = {tname}_methods,
    .tp_doc       = PyDoc_STR(
        {_tp_doc_c(cfg, module, tname)}),
}};
"""


def _capsule_getset_c(
    cfg: dict, module: str, cname: str, obj: str
) -> tuple[str, str]:
    """The composer's ``_capsule`` getter and its getset row (gh-2346).

    Declared by ``[module.X] capsule = "<name>"`` (or the shared
    ``capsule_name``), read through :func:`_config.published_capsule`, the one
    reader a handle uses too. The getter lends ``self->state`` -- the
    ``<sym>_state_t *`` -- through the shared
    :func:`~._context._parse.capsule_new_c`, so the capsule never frees the
    state and holds the composer alive (gh-2328), as every other producer's.

    The ``destroyed`` guard is the one ``close()`` sets: a capsule carries no
    liveness of its own, so lending a closed composer's state would hand a
    consumer a freed pointer it cannot detect.

    Returns ``("", "")`` when nothing is declared, so every existing composer
    renders byte-identically.
    """
    cap = C.published_capsule(cfg, module)
    if not cap:
        return "", ""
    fn = (
        f"static PyObject *\n"
        f"{cname}_get__capsule({obj} *self, void *Py_UNUSED(closure))\n"
        f"{{\n"
        f"    if (self->destroyed || !self->state) {{\n"
        f'        PyErr_SetString(PyExc_RuntimeError, "composer already closed");\n'
        f"        return NULL;\n"
        f"    }}\n"
        + _capsule_new_c("self->state", cap, cname, lent_flag="self->lent")
        + "\n}\n\n"
    )
    row = (
        f'    {{"_capsule", (getter){cname}_get__capsule, NULL,\n'
        f'     "Borrowed {cap} capsule for this composer.\\n\\n"\n'
        f'     "It never frees the composer, and keeps this object alive;\\n"\n'
        f'     "it is valid until the composer is closed.",\n'
        f"     NULL}},\n"
    )
    return fn, row


def _again_c(fail: str, release: str = "") -> str:
    """The closed guard again, after the last conversion (gh-2380).

    A composer method checks ``destroyed`` first and converts its arguments
    after, and converting runs Python (an ``__index__``, a ``__float__``)
    that can ``close()`` the composer; the backing then ran on a state
    ``close()`` had freed. *fail* is what the refusal returns.
    """
    return _inflight.recheck(
        "self",
        "k(self->state)",
        release,
        "composer already closed",
        fail=fail,
    )


def render_serializers(
    cfg: dict,
    module: str,
    cname: str,
    obj: str,
    seg_struct: str,
    segments_fn: str,
) -> tuple[str, str]:
    """Emit the ``[[module.X.serializers]]`` delegated serializer methods (gh-317).

    Each is a ``<Composer>.<name>(<params>) -> str`` that coerces its leading
    scalar/enum params (enums validate to their SSOT int), fetches the resolved
    segments, and delegates to the project's C serializer ``fn(<params>, segs,
    n)``. This is the sanctioned path for domain wire formats jm generates none
    of (SigMF / BLUE; see gh-313). Returns ``(funcs, method_rows)``."""
    sers = C.composer_serializers(cfg, module)
    if not sers:
        return "", ""
    funcs: list[str] = []
    rows: list[str] = []
    for s in sers:
        name, fn = s["name"], s["fn"]
        returns = s.get("returns", "str")
        params = list(s.get("params", []))
        decls, kwl, addrs, enum_val, call = [], [], [], [], []
        convs: list[str] = []
        fmt, barred = "", False
        for p in params:
            pn, pt = p["name"], p["type"]
            kwl.append(f'"{pn}"')
            bar = "|" if (p.get("default") is not None and not barred) else ""
            if bar:
                barred = True
            if p.get("enum"):
                addrs.append(f"&{pn}")
                e = p["enum"]
                decls.append(
                    f'    const char *{pn} = "{p.get("default", "")}";'
                )
                fmt += bar + "s"
                # gh-1026: the shared emitter, with this face's own result
                # spelling. Naming the choices here is the point of the
                # consolidation — it was the only thing separating this
                # refusal from the method-parameter one.
                enum_val.append(
                    _enumc.validate_c(pn, e, C.enums(cfg), result=f"_e_{pn}")
                )
                call.append(f"_e_{pn}")
            else:
                # gh-2035: the one tuple-parse slot, by the declared type.
                # This looked the format char up in a five-type table with
                # "i" as the fallback, so an `int64_t` was parsed four bytes
                # wide and -1 reached C as 4294967295.
                default = p.get("default")
                decl, fc, addr, conv = scalar_arg_c(
                    pn,
                    pt,
                    "" if default is None else str(default),
                    fail="return NULL;",
                    meta=scalar_meta(
                        pt,
                        f"composer module '{module}' serializer '{name}' "
                        f"params row '{pn}'",
                    ),
                )
                decls.append(decl)
                fmt += bar + fc
                addrs.append(addr)
                if conv:
                    convs.append(conv)
                call.append(pn)
        decls_s = "\n".join(decls)
        enum_s = "".join(f"{c}\n" for c in convs + enum_val)
        call_prefix = (", ".join(call) + ", ") if call else ""
        if params:
            py_sig = "PyObject *args, PyObject *kwds"
            parse = (
                f"    static char *kwlist[] = {{{', '.join(kwl)}, NULL}};\n"
                f"    if (!PyArg_ParseTupleAndKeywords("
                f'args, kwds, "{fmt}", kwlist,\n'
                f"            {', '.join(addrs)}))\n        return NULL;\n"
            )
            flags = "METH_VARARGS | METH_KEYWORDS"
            fnref = f"(PyCFunction)(void (*)(void)){cname}_{name}"
        else:
            py_sig = "PyObject *Py_UNUSED(ignored)"
            parse = ""
            flags = "METH_NOARGS"
            fnref = f"(PyCFunction){cname}_{name}"
        funcs.append(f"""static PyObject *
{cname}_{name}({obj} *self, {py_sig})
{{
    if (self->destroyed) {{
        PyErr_SetString(PyExc_RuntimeError, "composer already closed");
        return NULL;
    }}
{decls_s}
{parse}{enum_s}{_again_c("NULL")}    size_t _n; int _rep = 0, _cont = 0;
    const {seg_struct} *segs =
        {segments_fn}(self->state, &_n, &_rep, &_cont);
    char *_js = {fn}({call_prefix}segs, _n);
    if (!_js) {{
        PyErr_SetString(PyExc_RuntimeError, "{fn} failed");
        return NULL;
    }}
    PyObject *_s = PyUnicode_FromString(_js);
    free(_js);
    return _s;
}}
""")
        # gh-1499: a declared `doc` is the method's docstring on both
        # faces; without one each keeps the line it always had.
        # gh-2703: a serializer that takes params documents them, the stub's
        # text derived here behind the call line, as `_ml_doc_c` does.
        if params:
            from ._docstring import docstring_body

            _doc_c = _build_ml_doc(
                [
                    f"{name}({', '.join(p['name'] for p in params)})"
                    f" -> {returns}",
                    "",
                    *docstring_body(serializer_doc_lines(s), 8),
                ]
            )
        elif s.get("doc"):
            _doc_c = authored_c_doc(str(s["doc"]))
        else:
            _doc_c = f'"{name}(...) -> {returns}"'
        rows.append(f'    {{"{name}", {fnref},\n     {flags}, {_doc_c}}},\n')
    return "\n".join(funcs), "".join(rows)


def serializer_doc_lines(s: dict) -> "list[str]":
    """A ``[[module.X.serializers]]`` method's ``.pyi`` docstring (indent 8).

    Without params it is the line it always was: the declared ``doc``, or
    ``Serialise as <name>.`` With params (gh-2703) it is the numpy form a
    handle method takes, so each param has a ``Parameters`` entry -- with
    its manifest ``doc`` and, when it has one, its default on the type line
    (:func:`~._docstring.defaulted_ann`, spelled as a source field's
    default is). Neither face named a serializer's params at all, so a
    default reached the caller through no docstring. The runtime ``ml_doc``
    is derived from these lines (`render_serializers`).

    Examples
    --------
    >>> s = {"name": "sigmf", "params": [
    ...     {"name": "rate", "type": "double", "default": "1e6"}]}
    >>> [ln.strip() for ln in serializer_doc_lines(s)][4]
    'rate : float, default 1e6'
    >>> [ln.strip() for ln in serializer_doc_lines({"name": "blue"})]
    ['\"\"\"Serialise as blue.\"\"\"']
    """
    name = s["name"]
    params = list(s.get("params", []))
    authored = str(s.get("doc") or "")
    if not params:
        return authored_docstring(
            authored_doc_lines(authored) or [f"Serialise as {name}."], 8
        )
    return render_numpy_doc(
        None,
        name,
        [
            (
                p["name"],
                defaulted_ann(
                    _pyi_field_type(p),
                    kind_doc_default(p, _field_is_numeric(p)),
                ),
            )
            for p in params
        ],
        s.get("returns", "str"),
        override=authored or f"Serialise as {name}.",
        authored_doc=authored,
        param_docs={p["name"]: str(p["doc"]) for p in params if p.get("doc")},
        indent=8,
    )


# ── composer type (e.g. Composer) ────────────────────────────────────────────


def extra_methods(cfg: dict, module: str) -> "list[dict]":
    """The `[[module.X.extra_methods]]` rows a composer declares.

    gh-1190. A composer had no hook for a hand-written method: every other
    module kind gets a `*_extra.c` that jm includes and never touches, and
    `_composer.render_ext` builds `<cname>_ext.c` whole and included none. So
    a project needing one bespoke method on the generated type had three bad
    options — hand-edit a file `apply` discards, blind a ~3300-line file with
    `status_allow`, or do without.

    The hook alone would not have been shippable: nothing generated calls into
    an `_extra.c`, and unlike an object module there is no sacred fragment
    whose `PyMethodDef` rows survive regeneration, so a function there would
    be included and unreachable. The row has to be DECLARED, which is what
    this reads.

    Deliberately not spelled `methods`. On a capsule or a handle that word
    means "generate the wrapper from this signature"; here it means "a wrapper
    already exists, give it a row". One key with two meanings is the trap this
    repo has paid for four times.
    """
    return list(
        cfg.get("module", {}).get(module, {}).get("extra_methods", []) or []
    )


def _extra_method_rows(cfg: dict, module: str, type_name: str) -> str:
    """`PyMethodDef` rows for the extra methods attached to *type_name*.

    gh-1997: each row through `_extramethods.method_def_row`, the one
    emitter an ordinary object's `[[<obj>.extra_methods]]` shares.
    """
    return "".join(
        _extramethods.method_def_row(m)
        for m in extra_methods(cfg, module)
        if (m.get("type") or _default_extra_type(cfg, module)) == type_name
    )


def _extra_method_protos(cfg: dict, module: str) -> str:
    """Forward prototypes for every `extra_methods` row's ``fn`` (gh-1516).

    The rows sit in each type's ``PyMethodDef`` table, which is rendered with
    the type -- ABOVE the ``#include`` of ``<cname>_ext_extra.c``. Rendered by
    `_extramethods.prototypes` (gh-1997), which an object's rows share; the
    comment keeps naming the hook ``_ext_extra.c`` as it always has.
    """
    return _extramethods.prototypes(extra_methods(cfg, module), "_ext_extra.c")


def members(
    cfg: dict, module: str
) -> "list[tuple[str, str, str | None, str | None]]":
    """Every C function and Python member a composer module derives.

    gh-2838. ``(type, what, C name, Python member)`` per member, over
    the four types a composer publishes (the composer, its source, segment
    and timeline) and the module itself (``"the module"``: the types and
    the factories). The one place a row's name becomes a C name
    (``<Composer>_<serializer>``, ``<Source>_get_<field>`` /
    ``_set_<field>`` / ``_read_<field>`` / ``_replace_<field>``,
    ``<Source>_gen_<delegated>``, ``<Segment>_flat_<field>``,
    ``_attach_<field>``, ``_factory_<name>``) beside what jm writes for
    each type itself, tables included, each gated as its renderer gates it.
    *what* names the row for a message; the C name or the Python member is
    ``None`` where there is none (an ``extra_methods`` row's function is
    the author's). It names members and validates nothing.

    gh-2908: ``tests/test_gh2838_member_collisions.py`` requires this to be
    exactly what the render defines, over fixtures that between them run
    every line of this function, so a gate added here fails until a fixture
    turns it on.

    A Python member is a collision only inside one type: a method and a
    getset of a type share its dict, so the second silently replaces the
    first.

    >>> cfg = {"module": {"m": {"kind": "composer",
    ...     "oo": {"composer_type_name": "Mix"},
    ...     "serializers": [{"name": "to_meta"}]}}}
    >>> [(m[1], m[2]) for m in members(cfg, "m")
    ...  if m[1].startswith("serializer")][-1]
    ("serializer 'to_meta'", 'Mix_to_meta')
    """
    from ._csym import property_getter, property_setter

    oo = C.composer_oo(cfg, module)
    cname = oo.get("composer_type_name", "Composer")
    src = C.composer_source(cfg, module)
    seg = C.composer_segment(cfg, module)
    stname = src.get("type_name", "Source")
    gname = seg.get("type_name", "Segment")
    tl = C.composer_timeline(cfg, module).get("type_name")
    out: "list[tuple[str, str, str | None, str | None]]" = []

    def fn(t: str, what: str, c: "str | None", py: "str | None") -> None:
        out.append((t, what, c, py))

    def own(t: str, suffix: str, what: "str | None" = None) -> None:
        fn(t, what or f"the generated {suffix}", f"{t}_{suffix}", None)

    def method(t: str, name: str, what: "str | None" = None) -> None:
        fn(t, what or f"the generated {name}()", f"{t}_{name}", name)

    def prop(t: str, name: str, what: str, writable: bool = True) -> None:
        fn(t, what, property_getter(t, name), name)
        if writable:
            fn(t, what, property_setter(t, name), None)

    # The types: each a struct typedef and a type object, and, but for the
    # iterator, an attribute of the module. Labelled by role, so two given
    # one name are two members and not one named twice.
    for role, t in (
        ("source", stname),
        ("segment", gname),
        ("timeline", tl),
        ("composer", cname),
    ):
        if t:
            fn("the module", f"the {role} type", f"{t}Object", None)
            fn("the module", f"the {role} type", f"{t}Type", t)
    # `stream()` returns an iterator type named for the composer, which an
    # author's type of that name would define again.
    if truthy(C.composer_stream(cfg, module).get("stream")):
        it = f"{cname}Stream"
        for c in ("Object", "Type", "_dealloc", "_iter", "_next"):
            fn(it, "the stream iterator type", f"{it}{c}", None)

    # The enum tables, named for the enum (gh-2926).
    for e, table in _enumc.table_names(
        _enums_used(cfg, module),
        C.enums(cfg),
        decoded=_decoded_enums(cfg, module),
    ):
        fn("the module", f"enum '{e}'", table, None)

    # The helpers over the backing's segment structs, named for `backing`.
    backing = C.capsule_backing(cfg, module)
    for c in (
        f"_build_{backing}_segments",
        f"_free_{backing}_segments",
        f"_{backing}_segments_to_list",
    ):
        fn("the module", "the segment conversion", c, None)

    # The composer type.
    fn(cname, "the resolved-spec helper", f"_{cname}_resolved", None)
    own(cname, "getset", "the getset table")
    own(cname, "methods", "the method table")
    fn(cname, "the generated tp_init", f"{cname}_init", None)
    fn(cname, "the generated tp_new", f"{cname}_new", None)
    fn(cname, "the generated tp_dealloc", f"{cname}_dealloc", None)
    for name in ("execute", "compose", "close"):
        method(cname, name)
    fn(cname, "the generated __enter__", f"{cname}_enter", "__enter__")
    fn(cname, "the generated __exit__", f"{cname}_exit", "__exit__")
    for name in ("segments", "repeat", "continuous"):
        prop(cname, name, f"the generated {name}", writable=False)
    if truthy(C.composer_stream(cfg, module).get("stream")):
        method(cname, "stream")
    if truthy(C.composer_stream(cfg, module).get("to_dict")):
        method(cname, "to_dict")
        for c in ("obj_to_dict", "seg_keys", "src_keys"):
            what = "the to_dict() helper"
            fn(cname, what, f"_{cname}_{c}", None)
    jtbl = cfg.get("module", {}).get(module, {}).get("json", {})
    if C.composer_json(cfg, module) and not jtbl.get("to_json_fn"):
        # The reader jm generates, absent when the project's is delegated to.
        what = "the JSON reader"
        fn("the module", what, f"_{backing}_from_root", None)
        fn(cname, what, f"_{cname}_wrap_state", None)
    if C.composer_json(cfg, module):
        for name in ("from_json", "from_file", "to_json"):
            method(cname, name)
    if C.published_capsule(cfg, module):
        fn(
            cname,
            "the generated _capsule",
            property_getter(cname, "_capsule"),
            "_capsule",
        )
    for st in C.composer_settings(cfg, module):
        if isinstance(st, dict):
            prop(cname, st.get("name"), f"setting '{st.get('name')}'")
    for sr in C.composer_serializers(cfg, module):
        if isinstance(sr, dict):
            n = sr.get("name")
            fn(cname, f"serializer '{n}'", f"{cname}_{n}", n)

    # The source type: its fields, the rate every source has, the computed
    # properties, and the generator's methods when it generates.
    fn(stname, "the generated tp_init", f"{stname}_init", None)
    fn(stname, "the generated tp_dealloc", f"{stname}_dealloc", None)
    own(stname, "getset", "the getset table")
    # `_attach_bytes` is the one coercer every `bytes` field shares; a
    # complex or owned-pointer field gets `_attach_<name>` of its own, so
    # one of those named `bytes` defines it twice.
    shared_attach = False
    for f in src.get("fields") or []:
        if not isinstance(f, dict):
            continue
        n = f.get("name")
        what = f"source field '{n}'"
        prop(stname, n, what)
        own_attach = truthy(f.get("complex")) or _field_is_owned_ptr(f)
        if own_attach:
            fn(stname, what, f"_attach_{n}", None)
        if own_attach or truthy(f.get("bytes")):
            own(stname, f"replace_{n}", what)
        if f.get("get_fn"):
            own(stname, f"read_{n}", what)
        if truthy(f.get("bytes")) or (own_attach and n == "bytes"):
            shared_attach = True
    if shared_attach:
        fn(stname, "the shared bytes coercer", "_attach_bytes", None)
    # One host coercer per function the fields name (gh-1736).
    for c in dict.fromkeys(
        f.get("coerce_str_fn")
        for f in src.get("fields") or []
        if isinstance(f, dict)
    ):
        if c:
            what = f"coerce_str_fn '{c}'"
            fn("the module", what, host_coercer(c), None)
    if oo.get("discriminant") and oo.get("factories"):
        what = "the shared factory body"
        fn(stname, what, f"_{stname}_factory", None)
    prop(stname, "fs", "the generated fs")
    stored = {f.get("name") for f in src.get("fields") or []}
    for c in src.get("computed") or []:
        # A computed property named for a stored field is the list check's.
        if isinstance(c, dict) and c.get("name") not in stored:
            prop(
                stname,
                c.get("name"),
                f"computed property '{c.get('name')}'",
                writable=False,
            )
    # The standalone-generation methods, present when the source declares a
    # generator. `_source_generates` validates it at render; naming the
    # members must not, so this asks only whether the table is declared.
    extras = [r for r in extra_methods(cfg, module) if isinstance(r, dict)]
    home = _default_extra_type(cfg, module)
    g = src.get("generates")
    if g or any(r.get("type") == stname for r in extras):
        own(stname, "methods", "the method table")
    if g:
        own(stname, "ensure_gen")
        for name in SOURCE_GEN_NAMES:
            method(stname, name)
        # gh-2259: the generator's methods the source delegates, and the
        # `<name>_max_out` that comes with one that has it.
        names = g.get("methods") if isinstance(g, dict) else None
        declared = (
            {
                m.get("name"): m
                for m in C.methods(cfg, str(g.get("generator")))
                if isinstance(m, dict)
            }
            if isinstance(names, list)
            else {}
        )
        for name in names if isinstance(names, list) else []:
            if not isinstance(name, str):
                continue
            what = f"delegated method '{name}'"
            fn(stname, what, f"{stname}_gen_{name}", name)
            if _outbuf.has_max_out(declared.get(name) or {}):
                wrapper = f"{stname}_gen_{name}_max_out"
                fn(stname, what, wrapper, f"{name}_max_out")

    # The segment type.
    fn(gname, "the sources reader", f"_{gname}_sources_c", None)
    fn(gname, "the generated tp_init", f"{gname}_init", None)
    fn(gname, "the generated tp_new", f"{gname}_new", None)
    fn(gname, "the generated tp_dealloc", f"{gname}_dealloc", None)
    own(gname, "getset", "the getset table")
    own(gname, "methods", "the method table")
    prop(gname, "sources", "the generated sources", writable=False)
    method(gname, "sum")
    if tl:
        method(gname, "add")
    for f in seg.get("fields") or []:
        if isinstance(f, dict):
            prop(gname, f.get("name"), f"segment field '{f.get('name')}'")
    for f in _segment_flat_fields(cfg, module):
        fn(
            gname,
            f"flat source field '{f['name']}'",
            f"{gname}_flat_{f['name']}",
            f["name"],
        )

    # The timeline type, when declared.
    if tl:
        fn(tl, "the generated tp_init", f"{tl}_init", None)
        fn(tl, "the generated tp_dealloc", f"{tl}_dealloc", None)
        fn(tl, "the generated tp_new", f"{tl}_new", None)
        own(tl, "getset", "the getset table")
        own(tl, "methods", "the method table")
        own(tl, "as_mapping", "the mapping table")
        method(tl, "add")
        prop(tl, "segments", "the generated segments", writable=False)
        for name in ("iter", "length", "subscript"):
            fn(tl, f"the generated {name}", f"{tl}_{name}", None)

    # Hand-written methods: the function is the author's, the row is jm's.
    for r in extras:
        n = r.get("name")
        fn(r.get("type") or home, f"extra method '{n}'", None, n)

    # The source factories: module functions presetting the discriminant.
    for fac in oo.get("factories") or []:
        if isinstance(fac, str):
            fn("the module", f"factory '{fac}'", f"_factory_{fac}", fac)
    return out


def member_collisions(cfg: dict, module: str) -> "list[str]":
    """Two different members of a composer type that share a name.

    gh-2838. A serializer named ``execute``, a setting named ``repeat``, a
    source field named ``fs``, an ``extra_methods`` row named ``close``:
    each derives a C function or a type-dict key a member jm writes holds
    already, and each across lists, which the per-list check cannot see.
    Checked over :func:`members`. The same row twice is the list check's.

    >>> cfg = {"module": {"m": {"kind": "composer",
    ...     "oo": {"composer_type_name": "Mix"},
    ...     "serializers": [{"name": "execute"}]}}}
    >>> member_collisions(cfg, "m")[0][:70]
    "composer module 'm': the generated execute() and serializer 'execute' "
    """
    who = f"composer module '{module}'"
    out: "list[str]" = []
    seen: "dict[tuple[str, str], str]" = {}
    told: "set[tuple[str, str]]" = set()
    for tname, what, cfn, py in members(cfg, module):
        for key, slot, desc in (
            (cfn, ("c", cfn), f"the C name '{cfn}'"),
            (py, ("py", tname, py), f"the member '{py}' of {tname}"),
        ):
            if key is None:
                continue
            first = seen.setdefault(slot, what)  # type: ignore[arg-type]
            if first == what or (first, what) in told:
                continue
            told.add((first, what))
            out.append(
                f"{who}: {first} and {what} both define {desc}; "
                + (
                    "the scaffold would not compile."
                    if slot[0] == "c"
                    else "the second silently replaces the first."
                )
            )
    return out


def _default_extra_type(cfg: dict, module: str) -> str:
    """Which type an `extra_methods` row attaches to when it does not say.

    The composer type — the one a caller drives, and the one doppler#1086
    wanted `draws()` on. A composer publishes four types, so the key exists;
    defaulting it keeps the common case a three-line declaration.
    """
    return C.composer_oo(cfg, module).get("composer_type_name", "Composer")


def _field_doc_c(f: dict) -> str:
    """A source / segment field's getset doc: its manifest ``doc``, or NULL.

    gh-1499. The field's ``doc`` reached the stub, as the class docstring's
    ``Parameters`` entry, and never the runtime: every field getset carried
    ``NULL``, so ``help(Synth.freq)`` was empty beside a documented stub.
    """
    return authored_c_doc(str(f.get("doc") or ""))


# ── a field's doc: the struct member's, then the manifest's (gh-1703) ────────

#: The two field tables, each with the C struct its rows are members of.
_FIELD_TABLES = (
    ("source", C.composer_source),
    ("segment", C.composer_segment),
)


def field_member(f: dict) -> str:
    """The member of the table's own struct that field *f* is stored in.

    A scalar, enum or ranged field is the member of its own name. An owned
    buffer is its pointer member, :func:`buffer_members`' first half; when
    ``c_ptr`` names a path into a nested struct (``sync.bits``), the member of
    THIS struct is the path's first step, ``sync`` -- the one declaration the
    field stands for. A deeper step belongs to another struct, and reading it
    is the unscoped lookup gh-1300 removed.

    Examples
    --------
    >>> field_member({"name": "freq", "type": "double"})
    'freq'
    >>> field_member({"name": "sync", "bytes": True, "c_ptr": "sync.bits"})
    'sync'
    """
    if _field_is_buffer(f):
        return buffer_members(f)[0].split(".", 1)[0]
    return str(f["name"])


def _struct_field_docs(
    cfg: dict, module: str, root: "Path | None"
) -> "dict[str, dict[str, str]]":
    """``{struct: {member: doc}}`` from the headers the binding includes.

    The headers are the ones :func:`render_ext` ``#include``s -- the backing
    header and, when the source generates, the generator's -- and the project
    headers they include in turn, read from *root*'s ``native/inc``. The walk
    is gh-724's (``_object._included_member_docs``) and the parse gh-1167's
    (``_docstring.extract_struct_member_docs``), so a trailing ``/**<`` and a
    leading ``/** */`` block both count, exactly as for an object's property.

    The map is keyed by struct, and a caller asks for one struct only: a
    same-named member of any other struct these headers define is never an
    answer (gh-1300). ``{}`` without a *root*, which is every caller that
    renders for comparison rather than to write.
    """
    return _included_docs(cfg, module, root)[1]


def _included_docs(
    cfg: dict, module: str, root: "Path | None"
) -> "tuple[dict[str, str], dict[str, dict[str, str]], dict[str, str]]":
    """``(by_name, by_struct, struct_blocks)`` from the binding's headers.

    The one read of the headers :func:`render_ext` ``#include``s, transitively
    (``_object._included_member_docs``): member docs by bare name (what an
    enumerator's doc is), by struct (what a field's is), and the block each
    struct definition opens with (what a source or segment type's class doc
    is, gh-2283). All three empty without a *root*.
    """
    if root is None:
        return {}, {}, {}
    from ._object import _included_member_docs

    header = C.capsule_header(cfg, module) or INC.core_include(
        C.capsule_backing(cfg, module), cfg
    )
    gen = _source_generates(cfg, module)
    seeds = [header] + ([gen["header"]] if gen else [])
    text = "".join(f'#include "{h}"\n' for h in seeds)
    return _included_member_docs(INC.inc_dir(Path(root)), text)


def _header_field_docs(
    cfg: dict, module: str, root: "Path | None"
) -> "list[tuple[str, dict, str, str]]":
    """``(table, field, struct, header_doc)`` for every source/segment field.

    *header_doc* is ``""`` when the field's member carries no Doxygen, or its
    struct is not defined in a header the binding includes.
    """
    structs = _struct_field_docs(cfg, module, root)
    out = []
    for table, get in _FIELD_TABLES:
        tbl = get(cfg, module)
        struct = str(tbl.get("struct") or "")
        for f in tbl.get("fields", []):
            doc = structs.get(struct, {}).get(field_member(f), "")
            out.append((table, f, struct, doc))
    return out


def resolve_field_docs(cfg: dict, module: str, root: "Path | None") -> dict:
    """*cfg* with each composer field's ``doc`` read from its struct member.

    gh-1703. A source / segment field IS a member of the struct the composer
    wraps, and that member is documented in the header -- so the header is the
    field's documentation, and a manifest ``doc`` is the fallback for a member
    that has none. It is not a peer: where both exist the header wins, and
    ``jm status`` reports the two disagreeing (:func:`field_doc_drift`).

    Resolved once, here, into a copy of the manifest, so every face that reads
    a field's ``doc`` -- the runtime getset doc (:func:`_field_doc_c`), the
    ``.pyi`` class docstring (:func:`_pyi_doc_lines`) and the flat segment
    accessors, which reuse a source field's row -- reads the one answer. A
    second lookup per face is the peer pair gh-1499 was about.
    """
    import copy

    found = [
        (table, f["name"], doc)
        for table, f, _s, doc in _header_field_docs(cfg, module, root)
        if doc
    ]
    # gh-2283: the type's own documentation is its struct's, read in the
    # same pass and resolved into the same copy, so the `.pyi` class
    # docstring and `tp_doc` read the one answer -- as the fields do.
    by_name, _structs, blocks = _included_docs(cfg, module, root)
    classes = {
        table: blocks[str(get(cfg, module).get("struct") or "")]
        for table, get in _FIELD_TABLES
        if str(get(cfg, module).get("struct") or "") in blocks
    }
    values = _factory_value_docs(cfg, module, by_name)
    if not (found or classes or values):
        return cfg
    out = copy.deepcopy(cfg)
    tables = dict(_FIELD_TABLES)
    for table, name, doc in found:
        for f in tables[table](out, module).get("fields", []):
            if f.get("name") == name:
                f["doc"] = doc
    out.setdefault(_HEADER_DOCS_KEY, {})[module] = {
        **classes,
        "factories": values,
    }
    return out


#: Where :func:`resolve_field_docs` leaves the header-derived docs that are
#: not a field's on the resolved copy: ``{module: {"source": raw_block,
#: "segment": raw_block, "factories": {factory: doc}}}``. Transient render
#: state at the top level, beside no manifest table, so no table's
#: vocabulary gate reads it as a key the renderer takes (gh-1236).
_HEADER_DOCS_KEY = "_composer_header_docs"


def _header_docs(cfg: dict, module: str) -> dict:
    """*module*'s entry under :data:`_HEADER_DOCS_KEY`, or ``{}``."""
    return dict(cfg.get(_HEADER_DOCS_KEY, {}).get(module, {}))


def _factory_value_docs(
    cfg: dict, module: str, by_name: "dict[str, str]"
) -> "dict[str, str]":
    """``{factory: doc}`` -- what each factory's discriminant value means.

    gh-2283. A factory presets the discriminant to its own name, and that
    value is an ``[[enum]]`` choice; when the enum declares ``enumerators``,
    the enumerator's header doc is what the choice means. The mapping is the
    declared one gh-901 built for every other enum face
    (``C.enum_choice_docs``), never inferred from the discriminant field's
    prose: ``"tone: complex sinusoid."`` read out of a sentence is the guess
    gh-901 rules out.
    """
    from ._docstring import DoxyBlock, member_doc_key

    disc = C.composer_oo(cfg, module).get("discriminant")
    field = next(
        (
            f
            for f in C.composer_source(cfg, module).get("fields", [])
            if f.get("name") == disc
        ),
        None,
    )
    if not field or not field.get("enum"):
        return {}
    blocks = {
        member_doc_key(k): DoxyBlock(brief=v) for k, v in by_name.items()
    }
    values = C.enum_choice_docs(cfg, blocks).get(
        C.enum_doc_key(
            "string_enum:" + ",".join(C.enums(cfg).get(field["enum"], []))
        ),
        [],
    )
    docs = dict(values)
    return {
        fac: docs[fac]
        for fac in C.composer_oo(cfg, module).get("factories", [])
        if docs.get(fac)
    }


def field_doc_drift(root: Path, cfg: dict) -> "list":
    """Composer fields whose manifest ``doc`` disagrees with the header.

    gh-1703. The header's text is what renders (:func:`resolve_field_docs`),
    so a manifest ``doc`` beside it is a second copy nothing keeps equal --
    doppler carried 40 of them, drifted. Each disagreement is reported as a
    ``shadowed`` :class:`_docstring.ManifestDoc`, in the ``DOC`` section
    ``jm status`` already prints for manifest docs that do not render as
    written, so ``--check`` fails on it. Whitespace is not a disagreement:
    both sides are compared with runs of it collapsed.
    """
    from ._docstring import ManifestDoc

    def _norm(s: str) -> str:
        return " ".join(s.split())

    found = []
    for mod in C.modules(cfg):
        if not C.is_composer_module(cfg, mod):
            continue
        for table, f, struct, doc in _header_field_docs(cfg, mod, root):
            authored = str(f.get("doc") or "")
            if doc and authored and _norm(doc) != _norm(authored):
                found.append(
                    ManifestDoc(
                        f"module.{mod}.{table}.fields.{f['name']}.doc",
                        f"{struct}.{field_member(f)}: {doc}",
                        "shadowed",
                    )
                )
    return found


def render_composer_type(cfg: dict, module: str) -> str:
    """Emit the ``Composer`` ``PyTypeObject`` — the type that drives the backing
    ``wfm_compose_*`` kernel.

    Holds the opaque ``<backing>_state_t *`` directly (the capsule skeleton, as
    a type). ``__init__`` builds a transient ``<segment_struct>[]`` from the OO
    Segment/Synth objects and calls ``<backing>_create`` (which deep-copies,
    incl. each source's ``bits`` — so ownership stays with the Synth objects and
    the transient arrays are freed straight after). ``execute`` returns a
    zero-copy cf32 slice; ``compose`` drains a finite spec; ``segments`` /
    ``repeat`` / ``continuous`` reflect the resolved spec back as OO objects.
    JSON faces (``from_json`` / ``to_json``) land in the next slice."""
    backing = C.capsule_backing(cfg, module)
    sym = CSYM.backing_stem(cfg, backing)  # gh-1685: C symbols
    src = C.composer_source(cfg, module)
    seg = C.composer_segment(cfg, module)
    oo = C.composer_oo(cfg, module)
    src_t = src["type_name"]
    seg_t = seg["type_name"]
    seg_struct = seg["struct"]
    sources_member = seg.get("sources_member", "sources")
    count_member = seg.get("count_member", "n_sources")
    # gh-2747: a segment's sources as its struct's, the one spelling a
    # segment field's `get_fn` snapshot reads too.
    sources_fn = _segment_sources_fn(cfg, module)
    cname = oo.get("composer_type_name", "Composer")
    pkg = C.project_name(cfg)
    # gh-1736: wrapped, since the type and struct names set its width.
    rebuild_doc = _c_comment(
        f"Rebuild a list of {seg_t} objects from a resolved {seg_struct}[] "
        f"(deep-copies each source's bits so the new {src_t} objects own "
        "their own)."
    )

    # gh-560: when rebuilding source objects out of a resolved segment array,
    # deep-copy EVERY declared bytes field (`<name>` + `n_<name>`) rather than a
    # hardcoded `bits`/`n_bits`. Two bugs in one:
    #   * a source with no bytes field at all did not compile — the block
    #     referenced members that the struct never had, so a composer could only
    #     exist if its source looked like doppler's `wfm_source_t`;
    #   * a source with a bytes field under any other name, or with more than
    #     one (the multi-bytes case `_attach_bytes` already supports), had that
    #     field left ALIASING the composer state's buffer instead of owned, so
    #     the rebuilt object and the state both freed it.
    # Empty when the source declares no bytes field, which is the common case.
    #
    # gh-2718: the struct copy above already carries the whole member, so the
    # copy only duplicates a pointer that is there. It used to zero the
    # length of a NULL pointer, and a NULL pointer with a length is a
    # GENERATED member (doppler's `wfm_seq_t`: a PN or Gold run of `len` bits,
    # `bits` non-NULL for a literal only), so the copy composed a different
    # source. A `complex` stream is the same owned pair and was not
    # duplicated at all: the rebuilt source and the state both freed it.
    # Every alias is cleared before the first copy, as gh-1711's are below,
    # so a copy that fails leaves nothing the dealloc frees for the state.
    _ptrs = [
        owned_ptr(cfg, f)
        for f in src.get("fields", [])
        if _field_is_owned_ptr(f)
    ]
    _bufs = [
        buffer_members(f) for f in src.get("fields", []) if _field_is_buffer(f)
    ]
    src_bytes_copy = ""
    if _bufs:
        _undo = "".join(
            f"                    syn->src.{op.member} = NULL;\n"
            for op in _ptrs
        )
        src_bytes_copy = (
            "            {\n"
            + "".join(
                f"                const void *_b{i} = syn->src.{p};\n"
                f"                syn->src.{p} = NULL;\n"
                for i, (p, _ln) in enumerate(_bufs)
            )
            + "".join(
                f"""                if (_b{i}) {{
                    size_t _sz = syn->src.{ln} * sizeof *syn->src.{p};
                    void *_c = malloc(_sz ? _sz : 1);
                    if (!_c) {{
{_undo}                        Py_DECREF(syn);
                        Py_DECREF(srclist);
                        Py_DECREF(list);
                        return PyErr_NoMemory();
                    }}
                    memcpy(_c, _b{i}, _sz);
                    syn->src.{p} = _c;
                }}
"""
                for i, (p, ln) in enumerate(_bufs)
            )
            + "            }\n"
        )
    # gh-1711: an owned pointer is copied through its host function, so the
    # rebuilt source owns its own value and the state keeps its. Every alias
    # is cleared BEFORE the first copy, so a copy that fails leaves nothing
    # the rebuilt source's dealloc could free on the state's behalf.
    if _ptrs:
        src_bytes_copy += "            {\n"
        src_bytes_copy += "".join(
            f"                {op.ctype}_a{i} = ({op.ctype})"
            f"syn->src.{op.member};\n"
            f"                syn->src.{op.member} = NULL;\n"
            for i, op in enumerate(_ptrs)
        )
        src_bytes_copy += "".join(
            f"""                if (_a{i}
                    && !(syn->src.{op.member} = {op.copy_fn}(_a{i}))) {{
                    Py_DECREF(syn);
                    Py_DECREF(srclist);
                    Py_DECREF(list);
                    PyErr_SetString(PyExc_RuntimeError,
                                    "{op.copy_fn} returned NULL");
                    return NULL;
                }}
"""
            for i, op in enumerate(_ptrs)
        )
        src_bytes_copy += "            }\n"
    pkg_path = C.module_package_resolved(cfg, module)
    dotted = f"{pkg}.{pkg_path.replace('/', '.')}.{cname}"
    obj = f"{cname}Object"
    type_obj = f"{cname}Type"

    create_fn = composer_create_fn(cfg, module)  # gh-1758
    execute_fn = f"{sym}_execute"
    segments_fn = f"{sym}_segments"
    # gh-1716: `got` is the count `execute_fn` wrote into a `max` / `block`
    # array. compose() trims the array's dimension to it, which reads past
    # the allocation when it is larger; execute()'s slice clamps, but a
    # count past the buffer means the generator already wrote past it.
    execute_got_guard = _coerce.returned_count_c(
        "got", "max", f"{cname}.execute", "Py_DECREF(arr);"
    )
    compose_got_guard = _coerce.returned_count_c(
        "got",
        "block",
        f"{cname}.compose",
        "Py_DECREF(arr); Py_DECREF(chunks);",
        indent=" " * 8,
    )
    destroy_fn = f"{sym}_destroy"
    # gh-1755: under `create_why` the create names its refusal and the
    # constructor raises the sentence through `reason_raise_c`; with none it
    # keeps the fixed text, and without the key the lines are unchanged.
    _cw = create_why(cfg, module)
    ctor_why_decl = f"    {WHY_DECL}\n" if _cw else ""
    ctor_create = _create_call(
        cfg, module, "segs, n, repeat, continuous", WHY_C_ARG
    )
    ctor_raise = pending_error_c("return -1;") + reason_raise_c(
        f'PyErr_SetString(PyExc_ValueError, "{create_fn} failed");\n',
        WHY_LOCAL if _cw else "",
    )

    # segment scalar field copy lines (both directions). Ranged segment fields
    # also carry their `ranged` bitmask + <name>_hi companion across, so a
    # (lo, hi) draw survives the OO ⇄ struct conversion and from_json round-trip.
    fwd = _segment_copy_c(_segment_fields(cfg, module), "segs[i].", "seg->")
    back = _segment_copy_c(_segment_fields(cfg, module), "sg->", "src[i].")

    # JSON faces (gh-287 C2.3): from_json / from_file classmethods + to_json.
    # from_json/_file follow the regular <backing>_* convention; the serializer
    # is irregular (wfm's is wfm_spec_to_json, not wfm_compose_*), so its name +
    # any trailing literal args (wfm's headroom=0.0) are manifest-declared.
    jtbl = cfg.get("module", {}).get(module, {}).get("json", {})
    json_fns = ""
    json_rows = ""
    # Default: a generic SSOT-driven ser/de generated from the manifest fields
    # (reusable by any composer). `to_json_fn` is an opt-in escape hatch that
    # delegates to a hand-written serializer instead (e.g. wfm byte-compat).
    if C.composer_json(cfg, module) and jtbl.get("to_json_fn"):
        from_json_fn = jtbl.get("from_json_fn", f"{sym}_from_json")
        from_file_fn = jtbl.get("from_file_fn", f"{sym}_from_file")
        to_json_fn = jtbl.get("to_json_fn", f"{sym}_to_json")
        trailing = jtbl.get("to_json_trailing", [])
        trail = "" if not trailing else ", " + ", ".join(trailing)
        _why = json_why(cfg, module)
        from_json_call = _factory_refusal_c(
            sym, from_json_fn, "json", "ValueError", _why["from_json"]
        )
        from_file_call = _factory_refusal_c(
            sym,
            from_file_fn,
            "PyBytes_AS_STRING(pathobj)",
            "OSError",
            _why["from_file"],
            release="    Py_DECREF(pathobj);\n",
        )
        # gh-2856: the project's reader built the sources, so jm checks
        # each one in the state it returned, before wrapping it.
        state_check = _check_state_c(
            cfg, module, "st", f"{destroy_fn}(st);\nreturn NULL;"
        )
        json_fns = f"""
static PyObject *
{cname}_from_json(PyObject *cls, PyObject *args)
{{
    PyTypeObject *type = (PyTypeObject *)cls; /* alloc via cls: subclass round-trips */
    const char *json;
    if (!PyArg_ParseTuple(args, "s", &json))
        return NULL;
{from_json_call}{state_check}    {obj} *self = ({obj} *)type->tp_alloc(type, 0);
    if (!self) {{
        {destroy_fn}(st);
        return NULL;
    }}
    self->state = st;
    self->destroyed = 0;
    return (PyObject *)self;
}}

static PyObject *
{cname}_from_file(PyObject *cls, PyObject *args)
{{
    PyTypeObject *type = (PyTypeObject *)cls; /* alloc via cls: subclass round-trips */
    PyObject *pathobj;
    if (!PyArg_ParseTuple(args, "O&", PyUnicode_FSConverter, &pathobj))
        return NULL;
{from_file_call}{state_check}    {obj} *self = ({obj} *)type->tp_alloc(type, 0);
    if (!self) {{
        {destroy_fn}(st);
        return NULL;
    }}
    self->state = st;
    self->destroyed = 0;
    return (PyObject *)self;
}}

static PyObject *
{cname}_to_json({obj} *self, PyObject *Py_UNUSED(ignored))
{{
    if (self->destroyed) {{
        PyErr_SetString(PyExc_RuntimeError, "composer already closed");
        return NULL;
    }}
    size_t n;
    int repeat = 0, continuous = 0;
    const {seg_struct} *segs =
        {segments_fn}(self->state, &n, &repeat, &continuous);
    char *js = {to_json_fn}(segs, n, repeat, continuous{trail});
    if (!js) {{
        PyErr_SetString(PyExc_RuntimeError, "{to_json_fn} failed");
        return NULL;
    }}
    PyObject *s = PyUnicode_FromString(js);
    free(js);
    return s;
}}
"""
    elif C.composer_json(cfg, module):
        # gh-1706: the generated ser/de is jm's own parser, with no C
        # factory to name a reason, so a `*_why` key here would be read by
        # nobody -- refused rather than silently dropped.
        _declared = [k for k, v in json_why(cfg, module).items() if v]
        if _declared:
            raise ValueError(
                f"[module.{module}.json] declares "
                + ", ".join(f"{k}_why" for k in _declared)
                + ", but no to_json_fn: jm generates this composer's JSON "
                "reader itself, so there is no C factory whose reason it "
                "could carry. The *_why keys belong to the delegated path "
                "(to_json_fn / from_json_fn / from_file_fn); drop them or "
                "delegate."
            )
        json_fns = render_json_funcs(cfg, module)
    if C.composer_json(cfg, module):
        json_rows = (
            f'    {{"from_json", (PyCFunction){cname}_from_json,\n'
            f"     {COMPOSER_FLAGS['from_json']},\n"
            f"     {_ml_doc_c(cfg, module, f'{cname}.from_json', f'from_json(json) -> {cname}')}}},\n"
            f'    {{"from_file", (PyCFunction){cname}_from_file,\n'
            f"     {COMPOSER_FLAGS['from_file']},\n"
            f"     {_ml_doc_c(cfg, module, f'{cname}.from_file', f'from_file(path) -> {cname}')}}},\n"
            f'    {{"to_json", (PyCFunction){cname}_to_json, METH_NOARGS,\n'
            f"     {_ml_doc_c(cfg, module, f'{cname}.to_json', 'to_json() -> str')}}},\n"
        )

    # Feature 3 — a generated stream() iterator (drains execute into blocks),
    # so a project drops its hand-written `for blk in c.stream(n):` wrapper.
    stream_code = stream_row = ""
    if truthy(C.composer_stream(cfg, module).get("stream")):
        # gh-317 feature 1: an optional `realtime = fs` that paces the iterator
        # to an fs-Hz clock between blocks, IN the .so — so a project drops its
        # hand-written `paced()` helper over a SampleClock. The clock is opaque
        # (void *), created lazily on the first block, paced by sample count,
        # and destroyed with the iterator. Only emitted when the `realtime`
        # sub-table names the clock create/pace/destroy fns.
        rt = realtime_clock(cfg, module)
        rt_create = rt.get("clock_create", "")
        rt_pace = rt.get("pace", "")
        rt_destroy = rt.get("destroy", "")
        has_rt = bool(rt)
        rt_fields = "    double realtime;\n    void *clk;\n" if has_rt else ""
        rt_dealloc = (
            f"    if (self->clk)\n        {rt_destroy}(self->clk);\n"
            if has_rt
            else ""
        )
        # gh-343-review #1: the pace sleeps (to the block's ideal deadline), so
        # release the GIL around it — exactly like a `nogil` handle method —
        # or every other Python thread (e.g. a sink consumer) freezes for the
        # full per-block sleep. The clock create touches `self`, so it stays
        # under the GIL; only the blocking pace is wrapped.
        # gh-3188: a stop from C code ends the wait, and every later one, so
        # the loop would run on unpaced. `stopped` says so: StopIteration.
        rt_stopped = rt.get("stopped", "")
        rt_stop = (
            f"        if ({rt_stopped}()) {{ /* stopped: the iteration ends */\n"
            "            Py_DECREF(blk);\n"
            "            return NULL;\n"
            "        }\n"
            if rt_stopped
            else ""
        )
        rt_pace_code = (
            f"""    if (self->realtime > 0.0) {{
        if (!self->clk)
            self->clk = {rt_create}(self->realtime, 0);
{_inflight.opening("self", "        ")}        {rt_pace}(self->clk, (size_t)n);
{_inflight.closing("self", "        ", release="Py_DECREF(blk);")}{rt_stop}    }}
"""
            if has_rt
            else ""
        )
        # gh-3172: `block` left out is the manifest's default, and under
        # `realtime` with a `block_seconds` the samples of that long, at most
        # the default. A sentinel tells "left out" from the default given.
        blk_dflt = C.composer_stream_block(cfg, module)
        # A constant's name means nothing in Python: elided, as in the stub.
        blk_sig = blk_dflt if isinstance(blk_dflt, int) else "..."
        secs = C.stream_value(rt.get("block_seconds"))
        blk_checks = "".join(
            C.stream_value_check(v)
            for v in (
                C.composer_stream(cfg, module).get("stream_block_default"),
                rt.get("block_seconds"),
            )
        )
        blk_init = blk_dflt if secs is None else "PY_SSIZE_T_MIN"
        blk_left_out = (
            ""
            if secs is None
            else f"""    int _derived = 0; /* block is the latency, not a number given */
    if (block == PY_SSIZE_T_MIN) {{ /* left out */
        block = {blk_dflt};
        if (realtime > 0.0 && (double)block > realtime * {secs}) {{
            block = (Py_ssize_t)(realtime * {secs} + 0.5);
            if (block < 1)
                block = 1;
            _derived = 1;
        }}
    }}
"""
        )
        # gh-3189: a derived block is cut to the latency before the check
        # below measures it, so the misread (realtime=1.0) passed it as one
        # sample. When even one sample outlasts the latency, say so.
        rt_derived_check = (
            ""
            if secs is None
            else f"""if (_derived && realtime * {secs} < 1.0) {{
        char _rtmsg[256];
        snprintf(_rtmsg, sizeof _rtmsg,
            "stream(realtime=%g): one sample would take %.3g s. realtime is "
            "the SAMPLE RATE in Hz -- pass your fs (e.g. realtime=10e6), not "
            "a speed multiplier; 0 streams as fast as possible.",
            realtime, 1.0 / realtime);
        if (PyErr_WarnEx(PyExc_RuntimeWarning, _rtmsg, 1) < 0)
            return NULL;
    }}
    else """
        )
        rt_kw = '"block", "realtime", NULL' if has_rt else '"block", NULL'
        rt_decl = "    double realtime = 0.0;\n" if has_rt else ""
        rt_fmt = "|nd" if has_rt else "|n"
        rt_addr = ", &realtime" if has_rt else ""
        rt_init = (
            "    it->realtime = realtime;\n    it->clk = NULL;\n"
            if has_rt
            else ""
        )
        # The condition is already computed, so expose it rather than
        # documenting it: a negative rate cannot be a sample rate, and a
        # first block that would take longer than a minute of wall clock is
        # the misread (realtime=1.0 on a 4096 block is 68 minutes of silence)
        # far more often than it is the intent. A warning, not an error --
        # a 1 Hz telemetry stream is legitimate, and the caller can silence
        # it -- but it names the number and the unit, which silence cannot.
        rt_check = (
            """    if (realtime < 0.0) {
        PyErr_SetString(PyExc_ValueError,
            "realtime must be >= 0 (it is the sample rate in Hz to pace "
            "against; 0 streams as fast as possible)");
        return NULL;
    }
    """
            + rt_derived_check
            + """if (realtime > 0.0 && (double)block / realtime > 60.0) {
        /* snprintf, not PyErr_WarnFormat: PyUnicode_FromFormat has no
           floating-point conversion, and these numbers are the message. */
        char _rtmsg[320];
        snprintf(_rtmsg, sizeof _rtmsg,
            "stream(realtime=%g) paces at %g sample(s)/sec, so the first "
            "block of %lld would take %.0f s. realtime is the SAMPLE RATE "
            "in Hz -- pass your fs (e.g. realtime=10e6), not a speed "
            "multiplier; 0 streams as fast as possible.",
            realtime, realtime, (long long)block, (double)block / realtime);
        if (PyErr_WarnEx(PyExc_RuntimeWarning, _rtmsg, 1) < 0)
            return NULL;
    }
"""
            if has_rt
            else ""
        )
        # gh-2283: the signature line only. What `realtime` means -- a
        # SAMPLE RATE in Hz, never a speed multiplier -- is the docstring's
        # `Parameters` entry, one text for both faces (`member_doc_lines`).
        rt_sig = (
            f"stream(block={blk_sig}, realtime=0.0) -> iterator"
            if has_rt
            else f"stream(block={blk_sig}) -> iterator of complex64 blocks"
        )
        stream_code = f"""{blk_checks}/* Iterator returned by {cname}.stream(): drains execute() into blocks. */
typedef struct {{
    PyObject_HEAD
    PyObject  *composer; /* strong ref to the {cname} */
    Py_ssize_t block;
{rt_fields}{_inflight.struct_field() if has_rt else ""}}} {cname}StreamObject;

static PyTypeObject {cname}StreamType;

static void
{cname}Stream_dealloc({cname}StreamObject *self)
{{
{rt_dealloc}{_inflight.free("self") if has_rt else ""}    Py_XDECREF(self->composer);
    Py_TYPE(self)->tp_free((PyObject *)self);
}}

static PyObject *
{cname}Stream_iter(PyObject *self)
{{
    Py_INCREF(self);
    return self;
}}

static PyObject *
{cname}Stream_next({cname}StreamObject *self)
{{
    PyObject *blk =
        PyObject_CallMethod(self->composer, "execute", "n", self->block);
    if (!blk)
        return NULL;
    Py_ssize_t n = PyObject_Length(blk);
    if (n < 0) {{ /* error from execute */
        Py_DECREF(blk);
        return NULL;
    }}
    if (n == 0) {{ /* finite spec drained -> StopIteration (NULL, no exception) */
        Py_DECREF(blk);
        return NULL;
    }}
{rt_pace_code}    return blk;
}}

static PyTypeObject {cname}StreamType = {{
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name      = "{dotted}Stream",
    .tp_basicsize = sizeof({cname}StreamObject),
    .tp_flags     = Py_TPFLAGS_DEFAULT,
    .tp_dealloc   = (destructor){cname}Stream_dealloc,
    .tp_iter      = {cname}Stream_iter,
    .tp_iternext  = (iternextfunc){cname}Stream_next,
    .tp_doc       = PyDoc_STR("Iterator over {cname}.stream() blocks."),
}};

static PyObject *
{cname}_stream({obj} *self, PyObject *args, PyObject *kwds)
{{
    static char *kwlist[] = {{{rt_kw}}};
    Py_ssize_t block = {blk_init};
{rt_decl}    if (!PyArg_ParseTupleAndKeywords(args, kwds, "{rt_fmt}", kwlist,
            &block{rt_addr}))
        return NULL;
{blk_left_out}    if (block <= 0) {{
        PyErr_SetString(PyExc_ValueError, "block must be > 0");
        return NULL;
    }}
{rt_check}
    /* tp_alloc ZEROES the object, so a field nobody below names (gh-2272's
       inflight count and lock) starts empty rather than as garbage that
       dealloc would free (gh-2292). */
    {cname}StreamObject *it = ({cname}StreamObject *)
        {cname}StreamType.tp_alloc(&{cname}StreamType, 0);
    if (!it)
        return NULL;
    Py_INCREF(self);
    it->composer = (PyObject *)self;
    it->block = block;
{rt_init}    return (PyObject *)it;
}}

"""
        stream_row = (
            f'    {{"stream", (PyCFunction)(void (*)(void)){cname}_stream,\n'
            f"     METH_VARARGS | METH_KEYWORDS,\n"
            f"     {_ml_doc_c(cfg, module, f'{cname}.stream', rt_sig)}}},\n"
        )

    # Feature 5 — a generic `to_dict()`: serialize the *resolved* composition
    # (repeat / continuous / segments → [{<seg fields>, sources: [{<src
    # fields>}]}]) into a plain nested Python dict. Driven entirely by the SSOT
    # field names and the OO getsets (so enums render as strings, bits as
    # bytes), it is the generic introspection primitive any sidecar — SigMF,
    # BLUE, a CSV manifest — is built from in Python; jm generates none of those.
    to_dict_code = to_dict_row = ""
    if truthy(C.composer_stream(cfg, module).get("to_dict")):
        seg_keys = "".join(
            f'"{f["name"]}", '
            for f in C.composer_segment(cfg, module).get("fields", [])
        )
        src_keys = "".join(
            f'"{f["name"]}", '
            for f in C.composer_source(cfg, module).get("fields", [])
        )
        to_dict_code = f"""/* Serialize one resolved object's named fields into a dict via its getsets
 * (enums → str, bits → bytes) — generic over the SSOT field list. */
static PyObject *
_{cname}_obj_to_dict(PyObject *o, const char *const *keys)
{{
    PyObject *d = PyDict_New();
    if (!d)
        return NULL;
    for (Py_ssize_t i = 0; keys[i]; i++) {{
        PyObject *v = PyObject_GetAttrString(o, keys[i]);
        if (!v) {{ Py_DECREF(d); return NULL; }}
        int rc = PyDict_SetItemString(d, keys[i], v);
        Py_DECREF(v);
        if (rc < 0) {{ Py_DECREF(d); return NULL; }}
    }}
    return d;
}}

static const char *const _{cname}_seg_keys[] = {{ {seg_keys}NULL }};
static const char *const _{cname}_src_keys[] = {{ {src_keys}NULL }};

static PyObject *
{cname}_to_dict({obj} *self, PyObject *Py_UNUSED(ignored))
{{
    PyObject *r = _{cname}_resolved(self);
    if (!r)
        return NULL;
    PyObject *seglist = PyTuple_GET_ITEM(r, 0); /* borrowed */
    Py_ssize_t nseg = PyList_GET_SIZE(seglist);
    PyObject *segs_out = PyList_New(nseg);
    if (!segs_out)
        goto fail;
    for (Py_ssize_t i = 0; i < nseg; i++) {{
        PyObject *seg = PyList_GET_ITEM(seglist, i); /* borrowed */
        PyObject *sd = _{cname}_obj_to_dict(seg, _{cname}_seg_keys);
        if (!sd)
            goto fail_segs;
        PyObject *srcs = PyObject_GetAttrString(seg, "sources");
        if (!srcs) {{ Py_DECREF(sd); goto fail_segs; }}
        Py_ssize_t nsrc = PyList_GET_SIZE(srcs);
        PyObject *src_out = PyList_New(nsrc);
        if (!src_out) {{ Py_DECREF(srcs); Py_DECREF(sd); goto fail_segs; }}
        for (Py_ssize_t k = 0; k < nsrc; k++) {{
            PyObject *kd = _{cname}_obj_to_dict(
                PyList_GET_ITEM(srcs, k), _{cname}_src_keys);
            if (!kd) {{
                Py_DECREF(src_out); Py_DECREF(srcs); Py_DECREF(sd);
                goto fail_segs;
            }}
            PyList_SET_ITEM(src_out, k, kd); /* steals */
        }}
        Py_DECREF(srcs);
        int rc = PyDict_SetItemString(sd, "sources", src_out);
        Py_DECREF(src_out);
        if (rc < 0) {{ Py_DECREF(sd); goto fail_segs; }}
        PyList_SET_ITEM(segs_out, i, sd); /* steals */
    }}
    {{
        PyObject *out = Py_BuildValue(
            "{{s:O,s:O,s:N}}", "repeat", PyTuple_GET_ITEM(r, 1),
            "continuous", PyTuple_GET_ITEM(r, 2), "segments", segs_out);
        Py_DECREF(r);
        return out; /* Py_BuildValue stole segs_out via N */
    }}
fail_segs:
    Py_DECREF(segs_out);
fail:
    Py_DECREF(r);
    return NULL;
}}

"""
        to_dict_row = (
            f'    {{"to_dict", (PyCFunction){cname}_to_dict, METH_NOARGS,\n'
            f"     {_ml_doc_c(cfg, module, f'{cname}.to_dict', 'to_dict() -> dict')}}},\n"
        )

    # gh-317: additional delegated serializers (to_sigmf, …) over the segments.
    # gh-1190: rows for the hand-written methods declared in the manifest,
    # whose bodies live in the `*_extra.c` this module now includes.
    extra_rows = _extra_method_rows(cfg, module, cname)
    serializer_code, serializer_rows = render_serializers(
        cfg, module, cname, obj, seg_struct, segments_fn
    )

    # gh-1126: post-construction settings — the ctor kwarg and the setter
    # call. Both empty for a composer that declares none, so every existing
    # project renders byte-identically.
    settings_pop = _settings_pop_c(cfg, module)
    settings_apply = _settings_apply_c(cfg, module)
    settings_getset, settings_getset_rows = _settings_getset_c(
        cfg, module, cname, obj
    )
    capsule_getset, capsule_getset_row = _capsule_getset_c(
        cfg, module, cname, obj
    )
    # gh-2346: once the state has been lent, close() marks the composer
    # closed and leaves the free to dealloc -- a consumer that kept the
    # pointer (`retain`) keeps this object alive, so dealloc cannot run under
    # it. Rendered only for a composer that publishes a capsule.
    lends = bool(C.published_capsule(cfg, module))
    lent_field = (
        "    int                lent; /* gh-2346: the state was lent */\n"
        if lends
        else ""
    )
    close_free = (
        "        /* gh-2346: lent -> a borrower may still read it; dealloc\n"
        "           frees it once the last one lets go. */\n"
        f"        if (!self->lent)\n            {destroy_fn}(self->state);\n"
        if lends
        else f"        {destroy_fn}(self->state);\n"
    )
    dealloc_live = (
        "self->state && (!self->destroyed || self->lent)"
        if lends
        else "!self->destroyed && self->state"
    )

    # gh-2356: a second __init__ on a live composer built a new state and
    # never freed the old one -- it set `self->state = NULL` first. The
    # same contract a handle has (gh-178, gh-2346, gh-2272):
    #
    # * refused while the state is lent: a borrower holds the pointer, and
    #   there is one slot, so the old state can be neither freed nor kept;
    # * the new state is BUILT first, so a refused or failing re-init leaves
    #   the composer exactly as it was, where the handle's is left closed;
    # * only then is the old one released -- new calls refused, a GIL-free
    #   one in flight waited for -- and only if it is still live: `close()`
    #   frees without clearing the pointer, so a closed composer's is not.
    def _lent_refusal(indent: str, undo: str) -> str:
        return (
            f"{indent}if (self->lent) {{\n"
            f"{undo}"
            f"{indent}    PyErr_SetString(PyExc_RuntimeError,\n"
            f'{indent}        "{obj}: its state was lent as a capsule; a second "\n'
            f'{indent}        "__init__ would free it under the borrower");\n'
            f"{indent}    return -1;\n"
            f"{indent}}}\n"
        )

    # Checked twice, like the handle's liveness guard (gh-2273): at the top,
    # as the cheap early refusal, and again in the swap, because converting
    # the arguments runs Python (a seglist element's `__index__`, a kwarg)
    # that can lend the state after the first look. The lend is sticky, so
    # the second check only ever sees a lend the first one could not.
    reinit_refuse = _lent_refusal("    ", "") if lends else ""
    reinit_swap = (
        (
            _lent_refusal("    ", f"        {destroy_fn}(_jm_new);\n")
            if lends
            else ""
        )
        + "    if (self->state && !self->destroyed) {\n"
        f"        {sym}_state_t *_jm_old = self->state;\n"
        "        /* gh-2272: refuse new calls, then wait for a running one. */\n"
        "        self->destroyed = 1;\n"
        + _inflight.wait(
            "self",
            f"self->destroyed = 0; {destroy_fn}(_jm_new); return -1;",
        )
        + f"        {destroy_fn}(_jm_old);\n"
        "    }\n"
    )

    # gh-3119: the segment's rate, which nobody gave this source.
    readback_follows = _fs_follows_c(
        cfg, module, "            syn->_jm_fs_follows = 1;\n"
    )
    return f"""static PyTypeObject {type_obj}; /* fwd: from_json/from_file alloc */

typedef struct {{
    PyObject_HEAD
    {sym}_state_t *state;
    int                destroyed;
{lent_field}{_inflight.struct_field()}}} {obj};

/* Build a transient {seg_struct}[] from a list of {seg_t} objects. Each
 * source's bits pointer ALIASES the {src_t}'s owned buffer; {create_fn}
 * deep-copies it, so we free only these transient arrays afterwards. */
static {seg_struct} *
_build_{backing}_segments(PyObject *seglist, size_t *n_out)
{{
    Py_ssize_t nseg = PyList_GET_SIZE(seglist);
    {seg_struct} *segs = ({seg_struct} *)calloc((size_t)nseg, sizeof *segs);
    if (!segs) {{
        PyErr_NoMemory();
        return NULL;
    }}
    for (Py_ssize_t i = 0; i < nseg; i++) {{
        {seg_t}Object *seg = ({seg_t}Object *)PyList_GET_ITEM(seglist, i);
        size_t ns;
        {src["struct"]} *srcs = {sources_fn}(seg->sources, &ns);
        if (!srcs) {{
            for (Py_ssize_t j = 0; j < i; j++)
                free(segs[j].{sources_member});
            free(segs);
            return NULL;
        }}
        segs[i].{sources_member} = srcs;
        segs[i].{count_member} = ns;
{_fs_check_c(cfg, module)}{fwd}
    }}
    *n_out = (size_t)nseg;
    return segs;
}}

static void
_free_{backing}_segments({seg_struct} *segs, size_t n)
{{
    if (!segs)
        return;
    for (size_t i = 0; i < n; i++)
        free(segs[i].{sources_member}); /* NOT the bits — owned by {src_t} */
    free(segs);
}}

{rebuild_doc}
static PyObject *
_{backing}_segments_to_list(const {seg_struct} *src, size_t n)
{{
    PyObject *list = PyList_New((Py_ssize_t)n);
    if (!list)
        return NULL;
    for (size_t i = 0; i < n; i++) {{
        PyObject *srclist = PyList_New((Py_ssize_t)src[i].{count_member});
        if (!srclist) {{
            Py_DECREF(list);
            return NULL;
        }}
        for (size_t k = 0; k < src[i].{count_member}; k++) {{
            {src_t}Object *syn =
                ({src_t}Object *){src_t}Type.tp_alloc(&{src_t}Type, 0);
            if (!syn) {{
                Py_DECREF(srclist);
                Py_DECREF(list);
                return NULL;
            }}
            syn->src = src[i].{sources_member}[k]; /* scalars + bytes ptrs */
            syn->fs = src[i].fs;
{readback_follows}{src_bytes_copy}            PyList_SET_ITEM(srclist, (Py_ssize_t)k, (PyObject *)syn);
        }}
        {seg_t}Object *sg =
            ({seg_t}Object *){seg_t}Type.tp_alloc(&{seg_t}Type, 0);
        if (!sg) {{
            Py_DECREF(srclist);
            Py_DECREF(list);
            return NULL;
        }}
        sg->sources = srclist;
{back}
        PyList_SET_ITEM(list, (Py_ssize_t)i, (PyObject *)sg);
    }}
    return list;
}}

static void
{cname}_dealloc({obj} *self)
{{
    if ({dealloc_live})
        {destroy_fn}(self->state);
{_inflight.free("self")}    Py_TYPE(self)->tp_free((PyObject *)self);
}}

/* gh-2750: the type is a base type, so `__new__` alone (or a subclass whose
   `__init__` skips ours) hands out a composer with no state. It is born
   closed: every method and getter already refuses a closed composer, where
   a zeroed one read `self->state` through NULL. `tp_init` opens it. */
static PyObject *
{cname}_new(PyTypeObject *type, PyObject *args, PyObject *kwds)
{{
    (void)args;
    (void)kwds;
    {obj} *self = ({obj} *)type->tp_alloc(type, 0);
    if (!self)
        return NULL;
    self->destroyed = 1;
    return (PyObject *)self;
}}

static int
_pop_flag(PyObject *kw, const char *name, int *out)
{{
    PyObject *o = PyDict_GetItemString(kw, name); /* borrowed */
    if (o) {{
        int v = PyObject_IsTrue(o);
        if (v < 0)
            return -1;
        *out = v;
        if (PyDict_DelItemString(kw, name) < 0)
            return -1;
    }}
    return 0;
}}

static int
{cname}_init({obj} *self, PyObject *args, PyObject *kwds)
{{
{reinit_refuse}    int repeat = 0, continuous = 0;

    PyObject *kw = kwds ? PyDict_Copy(kwds) : PyDict_New();
    if (!kw)
        return -1;
    if (_pop_flag(kw, "repeat", &repeat) < 0 ||
        _pop_flag(kw, "continuous", &continuous) < 0) {{
        Py_DECREF(kw);
        return -1;
    }}
{settings_pop}
    PyObject *segments = NULL; /* borrowed */
    if (PyTuple_GET_SIZE(args) >= 1)
        segments = PyTuple_GET_ITEM(args, 0);
    {{
        PyObject *o = PyDict_GetItemString(kw, "segments");
        if (o) {{
            segments = o;
            if (PyDict_DelItemString(kw, "segments") < 0) {{
                Py_DECREF(kw);
                return -1;
            }}
        }}
    }}

    PyObject *seglist = NULL; /* owned list of {seg_t} */
    if (segments == NULL || segments == Py_None) {{
        /* Build a single {seg_t} from the remaining keyword arguments. */
        PyObject *empty = PyTuple_New(0);
        PyObject *one = empty ? PyObject_Call((PyObject *)&{seg_t}Type, empty, kw)
                              : NULL;
        Py_XDECREF(empty);
        Py_DECREF(kw);
        if (!one)
            return -1;
        seglist = PyList_New(1);
        if (!seglist) {{
            Py_DECREF(one);
            return -1;
        }}
        PyList_SET_ITEM(seglist, 0, one); /* steals */
    }} else {{
        if (PyDict_Size(kw) > 0) {{
            /* gh-1126: NAME the keys. With a segments list every leftover
             * kwarg was reported as a segments-vs-kwargs conflict, which is
             * the wrong problem whenever the real one is a misspelling or a
             * composer-level name that does not exist -- including, before
             * this, every attempt to guess at a setting. */
            PyObject *_k = PyDict_Keys(kw);
            PyErr_Format(PyExc_TypeError,
                "unexpected keyword argument(s) %R alongside a segments list;"
                " pass either segments or single-segment kwargs, not both",
                _k);
            Py_XDECREF(_k);
            Py_DECREF(kw);
            return -1;
        }}
        Py_DECREF(kw);
        if (PyObject_TypeCheck(segments, &{seg_t}Type)) {{
            seglist = PyList_New(1);
            if (!seglist)
                return -1;
            Py_INCREF(segments);
            PyList_SET_ITEM(seglist, 0, segments);
        }} else {{
            seglist = PySequence_List(segments); /* iterates a Timeline/list */
            if (!seglist)
                return -1;
        }}
    }}

    Py_ssize_t nseg = PyList_GET_SIZE(seglist);
    if (nseg < 1) {{
        PyErr_SetString(PyExc_ValueError, "need at least one segment");
        Py_DECREF(seglist);
        return -1;
    }}
    for (Py_ssize_t i = 0; i < nseg; i++) {{
        if (!PyObject_TypeCheck(PyList_GET_ITEM(seglist, i), &{seg_t}Type)) {{
            PyErr_SetString(PyExc_TypeError,
                            "segments must be {seg_t} objects");
            Py_DECREF(seglist);
            return -1;
        }}
    }}

    size_t n;
    {seg_struct} *segs = _build_{backing}_segments(seglist, &n);
    if (!segs) {{
        Py_DECREF(seglist);
        return -1;
    }}
    /* The transient segs' bits pointers ALIAS the Synth objects' buffers, so
     * seglist must outlive the create call below (which deep-copies them) --
     * dropping it earlier would, in the single-segment-kwargs path where
     * seglist is the sole owner, free the bits out from under the read. */
{ctor_why_decl}    {sym}_state_t *_jm_new = {ctor_create};
    _free_{backing}_segments(segs, n);
    Py_DECREF(seglist);
    if (!_jm_new) {{
{ctor_raise}        return -1;
    }}
{reinit_swap}    self->state = _jm_new;
    self->destroyed = 0;
{settings_apply}    return 0;
}}

static PyObject *
{cname}_execute({obj} *self, PyObject *args)
{{
    Py_ssize_t max;
    if (!PyArg_ParseTuple(args, "n", &max))
        return NULL;
    if (self->destroyed) {{
        PyErr_SetString(PyExc_RuntimeError, "composer already closed");
        return NULL;
    }}
    if (max < 0) {{
        PyErr_SetString(PyExc_ValueError, "n must be >= 0");
        return NULL;
    }}
    npy_intp dims[] = {{max}};
    PyObject *arr = PyArray_SimpleNew(1, dims, NPY_COMPLEX64);
    if (!arr)
        return NULL;
    float _Complex *out =
        (float _Complex *)PyArray_DATA((PyArrayObject *)arr);
    size_t got;
{_inflight.opening("self")}    got = {execute_fn}(self->state, out, (size_t)max);
{_inflight.closing("self", release="Py_DECREF(arr);")}{execute_got_guard}    PyObject *stop = PyLong_FromSsize_t((Py_ssize_t)got);
    PyObject *slice = stop ? PySlice_New(NULL, stop, NULL) : NULL;
    Py_XDECREF(stop);
    PyObject *view = slice ? PyObject_GetItem(arr, slice) : NULL;
    Py_XDECREF(slice);
    Py_DECREF(arr);
    return view;
}}

static PyObject *
{cname}_compose({obj} *self, PyObject *args, PyObject *kwds)
{{
    static char *kwlist[] = {{"block", NULL}};
    Py_ssize_t block = 4096;
    if (!PyArg_ParseTupleAndKeywords(args, kwds, "|n", kwlist, &block))
        return NULL;
    if (self->destroyed) {{
        PyErr_SetString(PyExc_RuntimeError, "composer already closed");
        return NULL;
    }}
    {{
        size_t n;
        int repeat = 0, continuous = 0;
        {segments_fn}(self->state, &n, &repeat, &continuous);
        if (continuous) {{
            PyErr_SetString(PyExc_ValueError,
                "cannot compose() a continuous spec; use execute()");
            return NULL;
        }}
    }}
    PyObject *chunks = PyList_New(0);
    if (!chunks)
        return NULL;
    for (;;) {{
        npy_intp dims[] = {{block}};
        PyObject *arr = PyArray_SimpleNew(1, dims, NPY_COMPLEX64);
        if (!arr) {{
            Py_DECREF(chunks);
            return NULL;
        }}
        float _Complex *out =
            (float _Complex *)PyArray_DATA((PyArrayObject *)arr);
        size_t got;
{_inflight.opening("self", "        ")}        got = {execute_fn}(self->state, out, (size_t)block);
{_inflight.closing("self", "        ", release="Py_DECREF(arr); Py_DECREF(chunks);")}        if (got == 0) {{
            Py_DECREF(arr);
            break;
        }}
{compose_got_guard}        PyArray_DIMS((PyArrayObject *)arr)[0] = (npy_intp)got; /* trim view */
        if (PyList_Append(chunks, arr) < 0) {{
            Py_DECREF(arr);
            Py_DECREF(chunks);
            return NULL;
        }}
        Py_DECREF(arr);
        if (got < (size_t)block)
            break;
    }}
    PyObject *result;
    if (PyList_GET_SIZE(chunks) == 0) {{
        npy_intp z[] = {{0}};
        result = PyArray_SimpleNew(1, z, NPY_COMPLEX64);
    }} else {{
        result = PyArray_Concatenate(chunks, 0);
    }}
    Py_DECREF(chunks);
    return result;
}}

/* (segments, repeat, continuous) of the resolved spec. */
static PyObject *
_{cname}_resolved({obj} *self)
{{
    if (self->destroyed) {{
        PyErr_SetString(PyExc_RuntimeError, "composer already closed");
        return NULL;
    }}
    size_t n;
    int repeat = 0, continuous = 0;
    const {seg_struct} *segs =
        {segments_fn}(self->state, &n, &repeat, &continuous);
    PyObject *list = _{backing}_segments_to_list(segs, n);
    if (!list)
        return NULL;
    return Py_BuildValue("(NOO)", list, repeat ? Py_True : Py_False,
                         continuous ? Py_True : Py_False);
}}

static PyObject *
{cname}_get_segments({obj} *self, void *closure)
{{
    (void)closure;
    PyObject *r = _{cname}_resolved(self);
    if (!r)
        return NULL;
    PyObject *segs = PyTuple_GET_ITEM(r, 0);
    Py_INCREF(segs);
    Py_DECREF(r);
    return segs;
}}

static PyObject *
{cname}_get_repeat({obj} *self, void *closure)
{{
    (void)closure;
    PyObject *r = _{cname}_resolved(self);
    if (!r)
        return NULL;
    PyObject *v = PyTuple_GET_ITEM(r, 1);
    Py_INCREF(v);
    Py_DECREF(r);
    return v;
}}

static PyObject *
{cname}_get_continuous({obj} *self, void *closure)
{{
    (void)closure;
    PyObject *r = _{cname}_resolved(self);
    if (!r)
        return NULL;
    PyObject *v = PyTuple_GET_ITEM(r, 2);
    Py_INCREF(v);
    Py_DECREF(r);
    return v;
}}

static PyObject *
{cname}_close({obj} *self, PyObject *Py_UNUSED(ignored))
{{
    if (!self->destroyed && self->state) {{
        /* gh-2272: refuse new calls, then wait for a running one. */
        self->destroyed = 1;
{_inflight.wait("self", "self->destroyed = 0; return NULL;")}{close_free}    }}
    Py_RETURN_NONE;
}}

static PyObject *
{cname}_enter({obj} *self, PyObject *Py_UNUSED(ignored))
{{
    Py_INCREF(self);
    return (PyObject *)self;
}}

static PyObject *
{cname}_exit({obj} *self, PyObject *args)
{{
    (void)args;
    return {cname}_close(self, NULL);
}}
{json_fns}
{settings_getset}{capsule_getset}static PyGetSetDef {cname}_getset[] = {{
    {{"segments", (getter){cname}_get_segments, NULL, NULL, NULL}},
    {{"repeat", (getter){cname}_get_repeat, NULL, NULL, NULL}},
    {{"continuous", (getter){cname}_get_continuous, NULL, NULL, NULL}},
{settings_getset_rows}{capsule_getset_row}    {{NULL, NULL, NULL, NULL, NULL}}
}};

{stream_code}{to_dict_code}{serializer_code}static PyMethodDef {cname}_methods[] = {{
    {{"execute", (PyCFunction){cname}_execute, {COMPOSER_FLAGS["execute"]},
     {_ml_doc_c(cfg, module, f"{cname}.execute", "execute(n) -> ndarray[complex64]")}}},
    {{"compose", (PyCFunction)(void (*)(void)){cname}_compose,
     {COMPOSER_FLAGS["compose"]},
     {_ml_doc_c(cfg, module, f"{cname}.compose", "compose(block=4096) -> ndarray[complex64]")}}},
    {{"close", (PyCFunction){cname}_close, METH_NOARGS,
     {_ml_doc_c(cfg, module, f"{cname}.close", "close() -> None")}}},
{_gluedoc.context_rows(cname, cname)}{stream_row}{to_dict_row}{serializer_rows}{json_rows}{extra_rows}    {{NULL, NULL, 0, NULL}}
}};

static PyTypeObject {type_obj} = {{
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name      = "{dotted}",
    .tp_basicsize = sizeof({obj}),
    .tp_flags     = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE,
    .tp_new       = {cname}_new,
    .tp_init      = (initproc){cname}_init,
    .tp_dealloc   = (destructor){cname}_dealloc,
    .tp_getset    = {cname}_getset,
    .tp_methods   = {cname}_methods,
    .tp_doc       = PyDoc_STR(
        {_tp_doc_c(cfg, module, cname)}),
}};
"""


# ── whole-module assembly + materialization ──────────────────────────────────


def _type_names(cfg: dict, module: str) -> list[str]:
    """The OO type names the module registers, in definition order."""
    names = [
        C.composer_source(cfg, module)["type_name"],
        C.composer_segment(cfg, module)["type_name"],
    ]
    tl = C.composer_timeline(cfg, module).get("type_name")
    if tl:
        names.append(tl)
    names.append(
        C.composer_oo(cfg, module).get("composer_type_name", "Composer")
    )
    return names


def _settings_getset_c(
    cfg: dict, module: str, cname: str, obj: str
) -> "tuple[str, str]":
    """The read/write attribute over a setting's getter/setter pair (gh-1126).

    Returns ``(functions, rows)``, both empty for a composer that declares no
    settings — so an existing project's `_ext.c` is byte-identical.

    A string-valued setting reads back as its ``[[enum]]`` name rather than
    the int, because that is what the constructor accepts: an attribute you
    cannot assign what you just read from is worse than no attribute.
    """
    rows = C.composer_settings(cfg, module)
    if not rows:
        return "", ""
    enums = C.enums(cfg)
    # The BARE convention -- `_enum_index` / `_enum_<name>` -- which is what
    # module functions, handles and composers all use and what
    # `render_enum_tables` emits for this module. Passing the cname here
    # produced `_enum_wc_seed_advance`, referencing a table nothing declared.
    prefix = ""
    fns, table = [], []
    for st in rows:
        n = st["name"]
        ctype = st.get("type", "int")
        ename = st.get("enum")
        # gh-2214: with `error` the setter's int is tested and a non-zero
        # one raises, on the attribute here and on the keyword
        # `_settings_apply_c` applies.
        validate_setter_error(_row(module, "settings", n), st, no_setter="")
        set_call = _setting_call_c(st, f"({ctype})_arg_{n}" if ename else "_v")
        guard = (
            "    if (self->destroyed) {\n"
            "        PyErr_SetString(PyExc_RuntimeError,"
            ' "composer already closed");\n'
        )
        if ename:
            # gh-1450: the one int -> string emitter, so a constant-bound
            # enum is searched here too.
            get_body = (
                _enumc.decode_c(
                    n,
                    ename,
                    f"{st['getter_fn']}(self->state)",
                    enums,
                    prefix=prefix,
                )
                + "\n"
            )
            set_conv = _enumc.validate_c(
                n,
                ename,
                enums,
                prefix=prefix,
                src="_s",
                result=f"_arg_{n}",
                fail="return -1;",
                indent="    ",
            )
            set_body = (
                f"    const char *_s = PyUnicode_AsUTF8(value);\n"
                f"    if (!_s) return -1;\n"
                f"{set_conv}"
                f"{set_call}"
                f"    return 0;\n"
            )
        else:
            # gh-2035: by the declared type, both ways. This was
            # `PyLong_AsLong` / `PyLong_FromLong` whatever the type, so a
            # `double` setting read back truncated.
            meta = _number_meta(ctype, _row(module, "settings", n))
            got = f"{st['getter_fn']}(self->state)"
            get_body = f"    return {meta['to_py'](got)};\n"
            set_body = (
                scalar_parse_c(
                    ctype, "value", "_v", "return -1;", label=n, meta=meta
                )
                + _again_c("-1")
                + set_call
                + "    return 0;\n"
            )
        fns.append(
            f"static PyObject *\n"
            f"{cname}_get_{n}({obj} *self, void *closure)\n"
            f"{{\n    (void)closure;\n{guard}        return NULL;\n"
            f"    }}\n{get_body}}}\n\n"
            f"static int\n"
            f"{cname}_set_{n}({obj} *self, PyObject *value, void *closure)\n"
            f"{{\n    (void)closure;\n{guard}        return -1;\n"
            f"    }}\n"
            f"    if (!value) {{\n"
            f"        PyErr_SetString(PyExc_AttributeError,"
            f' "cannot delete {n}");\n'
            f"        return -1;\n    }}\n{set_body}}}\n\n"
        )
        refusing = _setting_doc(st, runtime=True)
        doc_c = (
            _build_ml_doc(refusing)
            if refusing
            else authored_c_doc(str(st.get("doc") or ""))
        )
        table.append(
            f'    {{"{n}", (getter){cname}_get_{n},'
            f" (setter){cname}_set_{n},"
            f" {doc_c}, NULL}},\n"
        )
    return "".join(fns), "".join(table)


def _setting_call_c(st: dict, value: str, pad: int = 4) -> str:
    """The call of setting *st*'s ``setter_fn`` with C expression *value*.

    gh-2214: one spelling for both places a setting is applied -- the
    attribute's setter slot and the keyword ``tp_init`` applies after
    ``create_fn`` -- so a setter declaring ``error`` raises from both. Each
    of them returns ``int``, so a refusal leaves with ``return -1;``.

    >>> print(_setting_call_c({"setter_fn": "mix_set_g"}, "_v"), end="")
        mix_set_g(self->state, _v);
    """
    fn = st["setter_fn"]
    return setter_call_c(
        f"{fn}(self->state, {value})",
        property_declared_raise(st, fn),
        pad=pad,
    )


def _setting_doc(st: dict, *, runtime: bool) -> list[str]:
    """A refusing setting's docstring, on either face (gh-2214).

    ``[]`` unless the setting declares ``error``: every other setting keeps
    the attribute it had. With it, the docstring says what an assignment
    raises, from `_diagnostics.property_raises_doc` -- the pair
    `_setting_call_c` raises with -- through the renderers an object
    property's ``Raises`` goes through, so the runtime text is the stub's
    without its indent.
    """
    raises = property_raises_doc(st, st["setter_fn"])
    if not raises:
        return []
    summary = f"{st['name']} ({_setting_py_type(st)})."
    doc = str(st.get("doc") or "")
    if runtime:
        return render_runtime_doc(
            None, st["name"], [], "None", summary,
            authored_doc=doc, raises=raises,
        )  # fmt: skip
    return render_numpy_doc(
        None, st["name"], [], "None", summary,
        indent=8, authored_doc=doc, raises=raises,
    )  # fmt: skip


def _settings_pop_c(cfg: dict, module: str) -> str:
    """Pop each gh-1126 setting out of ``kw`` and convert it, before the split.

    Popped **before** the segments-vs-kwargs decision on purpose: anything
    left in ``kw`` is either a single-segment kwarg or an error, so a setting
    left in there would be handed to the segment constructor and reported as
    "pass either segments or single-segment kwargs, not both" — naming the
    wrong problem, which is the secondary complaint in gh-1126.

    Converted **here** rather than at apply time, so the value lives in a
    plain C local. Holding a borrowed or owned ``PyObject *`` across the
    segment building and ``create_fn`` would put a decref on every early
    return between the two, which is a leak waiting for the next branch added
    to this function.
    """
    rows = C.composer_settings(cfg, module)
    if not rows:
        return ""
    enums = C.enums(cfg)
    # The BARE convention -- `_enum_index` / `_enum_<name>` -- which is what
    # module functions, handles and composers all use and what
    # `render_enum_tables` emits for this module. Passing the cname here
    # produced `_enum_wc_seed_advance`, referencing a table nothing declared.
    prefix = ""
    out = [
        "    /* gh-1126: post-construction settings. Popped before the\n"
        "     * segments-vs-kwargs split so they are never mistaken for\n"
        "     * segment kwargs; applied after create_fn returns. */\n"
    ]
    for st in rows:
        n, ctype = st["name"], st.get("type", "int")
        val, flag = _setting_locals(n)
        out.append(f"    {ctype} {val} = 0;\n    int {flag} = 0;\n")
        if st.get("enum"):
            conv = _enumc.validate_c(
                n,
                st["enum"],
                enums,
                prefix=prefix,
                src="_s",
                result=f"_arg_{n}",
                fail="Py_DECREF(kw); return -1;",
                indent="            ",
            )
            body = (
                f"            const char *_s = PyUnicode_AsUTF8(_o);\n"
                f"            if (!_s) {{ Py_DECREF(kw); return -1; }}\n"
                f"{conv}"
                f"            {val} = ({ctype})_arg_{n};\n"
            )
        else:
            # gh-2035: the attribute's conversion, so the constructor and
            # the setter cannot disagree about a value.
            body = (
                scalar_parse_c(
                    ctype,
                    "_o",
                    "_v",
                    "{ Py_DECREF(kw); return -1; }",
                    label=n,
                    meta=_number_meta(ctype, _row(module, "settings", n)),
                    indent=" " * 12,
                )
                + f"            {val} = _v;\n"
            )
        out.append(
            f"    {{\n"
            f'        PyObject *_o = PyDict_GetItemString(kw, "{n}");\n'
            f"        if (_o) {{\n"
            f"{body}"
            f"            {flag} = 1;\n"
            f'            if (PyDict_DelItemString(kw, "{n}") < 0)'
            f" {{ Py_DECREF(kw); return -1; }}\n"
            f"        }}\n"
            f"    }}\n"
        )
    return "".join(out)


def _setting_locals(name: str) -> "tuple[str, str]":
    """The two C locals a setting's ``tp_init`` code declares: its value and
    whether it was passed.

    gh-1560: the flag was ``_st_<n>_set``, which is also the VALUE local of a
    sibling setting named ``<n>_set`` -- two settings ``gain`` and
    ``gain_set`` declared ``int _st_gain_set`` twice and the tree did not
    compile. ``_stset_<n>`` cannot be anyone's value local: those all begin
    ``_st_``, and the fourth character here is ``s``. Spelled once, here, so
    the declaration, the store and the test cannot disagree.

    >>> _setting_locals("gain"), _setting_locals("gain_set")
    (('_st_gain', '_stset_gain'), ('_st_gain_set', '_stset_gain_set'))
    """
    return f"_st_{name}", f"_stset_{name}"


def _settings_apply_c(cfg: dict, module: str) -> str:
    """Call each setting's ``setter_fn`` once ``create_fn`` has returned."""
    rows = C.composer_settings(cfg, module)
    if not rows:
        return ""
    out = []
    for st in rows:
        val, flag = _setting_locals(st["name"])
        call = _setting_call_c(st, val, pad=8)
        # gh-2214: a refusing setter is a block, so it is braced; the bare
        # call keeps the render it always had.
        out.append(
            f"    if ({flag}) {{\n{call}    }}\n"
            if property_declared_raise(st, st["setter_fn"])
            else f"    if ({flag})\n{call}"
        )
    return "".join(out)


def render_ext(cfg: dict, module: str, root: "Path | None" = None) -> str:
    """Assemble the full ``<module>_ext.c`` for a composer module (gh-287).

    Concatenates the enum tables and the source / segment / timeline / composer
    types, then emits the module method table (the source factories) and the
    ``PyInit`` that readies and registers every type. The DSP kernels stay in
    the backing ``_core.c``; this file is pure generated glue."""
    backing = C.capsule_backing(cfg, module)
    header = C.capsule_header(cfg, module) or INC.core_include(backing, cfg)
    mp = C.module_paths(module)
    leaf = mp.leaf
    # gh-1190: the hand-written hook every other module kind already has.
    # jm `#include`s it and never touches it, exactly as `_render` does for an
    # object module's `<mod>_ext_extra.c`. Absent unless the project wrote one,
    # so a composer that needs none gains nothing. *root* is optional because
    # several callers render for comparison rather than to write; without it
    # the include is simply not emitted, which is the same answer as "the file
    # is not there".
    #
    # gh-1516: a declared `extra_methods` row includes it unconditionally.
    # Its `fn` is defined nowhere else, so without the file the build fails
    # either way -- and "playlist_ext_extra.c: No such file" names the fix,
    # where an undefined static named only the function. It also makes the
    # binding independent of whether the author wrote the file before or
    # after the `apply` that declared the row.
    _extra_c = f"{mp.cname}_ext_extra.c"
    _extra_include = (
        f'\n#include "{_extra_c}"  /* hand-written — jm never modifies */\n'
        if extra_methods(cfg, module)
        or (
            root is not None
            and (INC.src_path(root, mp.cname, cfg) / _extra_c).exists()
        )
        else ""
    )

    # The generic generated JSON path pulls in cJSON + stdio (file read); the
    # delegation path (json.to_json_fn) needs neither here.
    jtbl = cfg.get("module", {}).get(module, {}).get("json", {})
    gen_json = C.composer_json(cfg, module) and not jtbl.get("to_json_fn")
    json_header = jtbl.get("header", "cJSON.h")
    json_includes = (
        f'#include <stdio.h>\n#include "{json_header}"\n' if gen_json else ""
    )

    # Standalone generation pulls in the composed generator's header and the
    # project's straight-C bridge declaration (source config -> generator state).
    # gh-317: the realtime stream's clock fns need their header.
    _rt = realtime_clock(cfg, module)
    # <stdio.h> for the pacing warning's snprintf. It is emitted here rather
    # than left to json_includes above, because the two features are
    # independent: a composer with realtime and without JSON would otherwise
    # call snprintf undeclared.
    rt_includes = ("#include <stdio.h>\n" if _rt and not gen_json else "") + (
        "".join(
            f'#include "{h}"\n'
            for h in dict.fromkeys(
                (_rt.get("header"), _rt.get("stopped_header"))
            )
            if h
        )
    )

    # gh-343: a delegated serializer's C fn lives in an arbitrary project header
    # (e.g. wfm/wfm_writer.h), not an auto-included <dep>_core.h — so emit each
    # serializer's optional `header`, or its call is an implicit declaration
    # that miscompiles (a str fn read as int). Deduped, in declaration order.
    _ser_headers: list[str] = []
    for _s in C.composer_serializers(cfg, module):
        _h = _s.get("header")
        if _h and _h not in _ser_headers:
            _ser_headers.append(_h)
    serializer_includes = "".join(f'#include "{h}"\n' for h in _ser_headers)

    gen = _source_generates(cfg, module)
    gen_includes = f'#include "{gen["header"]}"\n' if gen else ""

    # gh-998: the bridge and the computed-property fns are the project's own
    # straight C, and used to be declared right here as `extern` lines — the
    # only place their signatures existed, so a C test or benchmark could
    # reach them only by writing a second copy. They are published in
    # `<cname>_bridge.h` now and included, which is what makes the count one.
    if render_bridge_h(cfg, module):
        bridge = INC.include(bridge_h(module, cfg), cfg)
        gen_includes += f'#include "{bridge}"\n'

    # gh-1583: the include of a jm header is spelled by the layout.
    _common_h = INC.include("clib_common.h", cfg)
    # gh-1736: wrapped, since the module and backing names set its width.
    banner = _c_comment(
        f"{mp.cname}_ext.c — composer extension for `{backing}`"
        " (generated by jm; gh-287).",
        first=" * ",
        close=False,
    )
    parts = [
        f"""/*
{banner}
 *
 * The Synth / Segment / Timeline / Composer OO types live here, in the .so;
 * the composition kernels stay hand-written in the backing _core.c.
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#define NPY_NO_DEPRECATED_API NPY_1_7_API_VERSION
#include <numpy/arrayobject.h>
#include "{_common_h}"
#include <stdlib.h>
#include <string.h>

#include "{header}"
{gen_includes}{json_includes}{rt_includes}{serializer_includes}
{_coerce.TU_HELPERS_C}""",
        _extra_method_protos(cfg, module),
        render_enum_tables(cfg, module),
        render_range_helper(cfg, module),
        render_source_type(cfg, module),
        render_segment_type(cfg, module),
    ]
    if C.composer_timeline(cfg, module).get("type_name"):
        parts.append(render_timeline_type(cfg, module))
    parts.append(render_composer_type(cfg, module))

    # gh-1190: after the types, so a hand-written method can call anything jm
    # declared above it — the same ordering `_render` uses for an object
    # module's per-object extra, and the reason `_ext_prologue.c` had to exist
    # separately there for the one hook that goes BEFORE.
    if _extra_include:
        parts.append(_extra_include)

    # module method table — the source factories.
    rows = factory_method_rows(cfg, module)
    table = "\n".join(rows)
    parts.append(f"""static PyMethodDef _methods[] = {{
{table}
    {{NULL, NULL, 0, NULL}}
}};

static struct PyModuleDef _moduledef = {{
    PyModuleDef_HEAD_INIT, "{leaf}", {module_m_doc(cfg, module)}, -1, _methods,
    NULL, NULL, NULL, NULL
}};
""")

    types = _type_names(cfg, module)
    ready = "\n".join(
        f"    if (PyType_Ready(&{t}Type) < 0) return NULL;" for t in types
    )
    # The stream() iterator is an internal type — readied but not module-exposed.
    if truthy(C.composer_stream(cfg, module).get("stream")):
        cn = C.composer_oo(cfg, module).get("composer_type_name", "Composer")
        ready += f"\n    if (PyType_Ready(&{cn}StreamType) < 0) return NULL;"
    add = "\n".join(
        f"    Py_INCREF(&{t}Type);\n"
        f'    PyModule_AddObject(m, "{t}", (PyObject *)&{t}Type);'
        for t in types
    )
    parts.append(f"""PyMODINIT_FUNC
PyInit_{leaf}(void)
{{
    import_array();
{ready}
    PyObject *m = PyModule_Create(&_moduledef);
    if (!m) return NULL;
{add}
{_procglobal.init_tail_c(cfg, module)}    return m;
}}
""")
    # gh-1863: the lookup only where some emitted call site uses it.
    return _drop_lookup_if_uncalled("\n".join(parts), cfg, module)


def render_cmake(cfg: dict, module: str) -> str:
    """Render the composer module's ``CMakeLists.txt`` — one Python-extension
    target linking the ``link = true`` dependency cores + ``extra_link_libs``,
    dropping the ``.so`` into the (optionally overridden) package directory.
    Mirrors the capsule CMake generator."""
    mp = C.module_paths(module)
    cname = mp.cname
    out_pkg = C.module_package_resolved(cfg, module)
    link_cores = C.dep_link_libs(C.capsule_depends_on(cfg, module))
    extra = C.capsule_extra_link_libs(cfg, module)
    link_lines = "".join(f"    {lib}\n" for lib in link_cores + extra)
    # The generic generated JSON path needs the project's cJSON header on the
    # include path (declared via json.include_dir; delegation needs nothing).
    jtbl = cfg.get("module", {}).get(module, {}).get("json", {})
    gen_json = C.composer_json(cfg, module) and not jtbl.get("to_json_fn")
    inc = " " + INC.CMAKE_INC
    if gen_json and jtbl.get("include_dir"):
        inc += f"\n    {jtbl['include_dir']}"
    return R.with_extra_cmake(
        f"""if({_modplatforms.cmake_guard(cfg, module)})

# {cname} — composer extension for `{C.capsule_backing(cfg, module)}` (gh-287).
# The OO types live in the .so; kernels are in the backing _core.c.
# Generated by just-makeit from [module.{module}] — edit the manifest, not this.
{_capsule.extension_cmake(module, link_lines, out_pkg, inc)}
endif()
{_cli_cmake_block(cfg, module, link_cores, extra)}""",
        cname,
    )


def _cli_cmake_block(
    cfg: dict, module: str, link_cores: list, extra: list
) -> str:
    """CMake for the optional standalone c-face CLI (a pure-C tool — no Python,
    so it sits outside the BUILD_PYTHON guard)."""
    cli = composer_cli(cfg, module)
    if not C._truthy(cli.get("enabled")):
        return ""
    mp = C.module_paths(module)
    prog = cli_program(cfg, module)
    libs = "".join(f"    {lib}\n" for lib in link_cores + extra)
    return f"""
# {prog} — generated c-face composer CLI (gh-287). Pure C; no Python.
add_executable({prog} {mp.cname}_cli.c)
target_link_libraries({prog} PRIVATE
{libs})
target_include_directories({prog} PRIVATE {INC.CMAKE_INC})
"""


def _field_is_numeric(f: dict) -> bool:
    """A source/segment field whose value is numeric (a scalar ``float``/``int``
    or a ranged ``… | tuple`` of them) — i.e. anything that is not an enum
    string, a ``bytes`` buffer, or a ``complex`` stream. Used to decide whether
    a docstring default is rendered bare (``0.0``) or quoted (``"tone"``)."""
    return (
        not f.get("enum")
        and not truthy(f.get("bytes"))
        and not truthy(f.get("complex"))
    )


def _pyi_field_type(f: dict) -> str:
    """The ``.pyi`` annotation type for a source/segment field."""
    if _field_is_owned_ptr(f):
        return f.get("_py_accepts", "str | None")
    if f.get("enum"):
        return "str"
    if truthy(f.get("bytes")):
        return "bytes | None"
    if truthy(f.get("complex")):
        # gh-1724: a complex stream is an array argument, spelled by the one
        # helper every face calls.
        return f"{T.array_param_annotation('float _Complex')} | None"
    # gh-2035: the one answer to "what does this scalar read as" -- a
    # `bool` field reads back a bool, a complex one a complex.
    scalar = T.scalar_py_annotation(f["type"])
    if f.get("_ranged"):  # scalar, or a (lo, hi) per-repeat uniform draw
        return f"{scalar} | tuple[{scalar}, {scalar}]"
    return scalar


def _setting_py_type(st: dict) -> str:
    """What a setting reads as and accepts: its ``[[enum]]`` choice string,
    or its declared type's Python type (gh-2035: every one said ``int``).

    >>> _setting_py_type({"type": "double"})
    'float'
    >>> _setting_py_type({"type": "int", "enum": "mode"})
    'str'
    """
    if st.get("enum"):
        return "str"
    return T.scalar_py_annotation(st.get("type", "int"))


def _pyi_field_read_type(f: dict) -> str:
    """What reading a field returns: an owned pointer reads as its text form
    (gh-1711); every other field reads as it is assigned."""
    return "str | None" if _field_is_owned_ptr(f) else _pyi_field_type(f)


def _pyi_field_attr(f: dict) -> list[str]:
    """The class-body lines declaring one read/write field.

    A plain annotation when reading and assigning share a type; a property
    and its setter for an owned pointer, which is assigned a host object or
    its text and reads back as the text (gh-1711).
    """
    n = f["name"]
    if not _field_is_owned_ptr(f):
        return [f"    {n}: {_pyi_field_type(f)}"]
    return [
        "    @property",
        f"    def {n}(self) -> {_pyi_field_read_type(f)}: ...",
        f"    @{n}.setter",
        f"    def {n}(self, value: {_pyi_field_type(f)}) -> None: ...",
    ]


def _pyi_field_sig(fields: list[dict]) -> str:
    """Keyword signature fragment for a source/segment field list."""
    return ", ".join(
        f"{f['name']}: {_pyi_field_type(f)} = ..." for f in fields
    )


def _pyi_doc_lines(
    type_name: str,
    fields: list[dict],
    enum_reg: dict[str, list[str]],
    raw_block: str = "",
    raises: "list[tuple[str, str]] | None" = None,
) -> list[str]:
    """4-space-indented numpy-style class docstring from a field list (gh-375).

    gh-747: layout, wrapping and delimiters are `_docstring.class_docstring`'s;
    this function's job is deriving each field's type line and notes.

    gh-2283: *raw_block* is the Doxygen block the type's struct opens with
    (:func:`resolve_field_docs`). Its ``@brief`` is the summary and its body
    the extended description -- the shape a handle takes from its
    ``create_fn`` (``_handle._pyi_class_docstring``) -- and its block tags
    the ``Notes`` / ``Warnings`` / ``See Also`` (gh-3080); without one the
    summary is ``"<Type>."``, as it always was.
    """
    from ._docstring import group_paragraphs, parse_doxygen_block

    block = parse_doxygen_block(raw_block) if raw_block else None
    summary = block.brief if block and block.brief else f"{type_name}."
    body = group_paragraphs(block.body) if block and block.brief else []
    tags = block.tags if block and block.brief else []
    params: list[ClassParam] = []
    for f in fields:
        ann = _pyi_field_type(f)
        # gh-2703: through the clause every face appends. A numeric field
        # (incl. a ranged ``float | tuple[float, float]``) is spelled as a
        # number, a string / enum default is quoted; a buffer, stream or
        # owned pointer with none starts as ``None``.
        dflt = kind_doc_default(f, _field_is_numeric(f))
        if not dflt and (
            truthy(f.get("bytes"))
            or truthy(f.get("complex"))
            or _field_is_owned_ptr(f)
        ):
            dflt = "None"
        type_line = defaulted_ann(f"{f['name']} : {ann}", dflt)
        # Optional per-field description (manifest ``doc =``), then — for an
        # enum field — its choice list. Both are wrapped by the shared builder
        # at CLASS_DESC_WIDTH; gh-744's measured case was a 695-column
        # manifest `doc =` on doppler's `background` field.
        notes: list[str] = []
        # gh-1499: through `inspect.cleandoc`, as an object's init param is
        # (`_stubs._pdesc`) -- this passed it raw, so the continuation lines
        # of a doc in an indented TOML table kept that indent.
        authored = "\n".join(authored_doc_lines(str(f.get("doc") or "")))
        if authored:
            notes.append(authored)
        if f.get("enum"):
            choices = enum_reg.get(f["enum"], [])
            if choices:
                choice_str = ", ".join(f'``"{c}"``' for c in choices)
                notes.append(f"One of {choice_str}.")
        params.append(ClassParam(type_line, tuple(notes)))
    return class_docstring(
        summary, body=body, params=params, raises=raises or (), tags=tags
    )


def _check_raises(cfg: dict, module: str) -> "list[tuple[str, str]]":
    """The ``Raises`` entry a constructor that builds a source gets from
    :func:`check_fn` (gh-2856), or none."""
    fn = check_fn(cfg, module)
    if not fn:
        return []
    return [
        (
            "ValueError",
            f"The fields given are not a whole source: ``{fn}`` refused "
            "them, and its sentence is the message.",
        )
    ]


def _fs_check_raises(cfg: dict, module: str) -> "list[tuple[str, str]]":
    """The ``Raises`` entry the composer gets from :func:`fs_check_fn`
    (gh-3119), or none."""
    fn = fs_check_fn(cfg, module)
    if not fn:
        return []
    return [
        (
            "ValueError",
            f"A source's own ``fs`` contradicts its segment's: ``{fn}`` "
            "refused the pair, and its sentence is the message.",
        )
    ]


def type_doc_lines(cfg: dict, module: str) -> "dict[str, list[str]]":
    """``{type_name: docstring lines}`` for every type the module defines.

    gh-2283. The ONE definition of each composer type's class docstring:
    :func:`render_pyi` splices these lines into the class body, and each
    type's ``tp_doc`` is derived from them (:func:`_tp_doc_c`), the rule
    gh-642 set for an object and gh-1499 for a handle. ``tp_doc`` was a fixed
    sentence per type -- ``"Synth — one composable source configuration."``
    -- beside a stub documenting every field, so ``help(Synth)`` listed no
    keyword the stub did.

    Lines are the stub's: delimiters included, 4-space indented.
    """
    enum_reg = C.enums(cfg)
    src = C.composer_source(cfg, module)
    seg = C.composer_segment(cfg, module)
    src_fields = _source_fields(cfg, module)
    seg_fields = _segment_fields(cfg, module)
    # gh-2678: the source's trailing `fs` is its own row, the one its
    # `tp_init` default and getset doc render from -- not the segment's.
    out = {
        src["type_name"]: _pyi_doc_lines(
            src["type_name"],
            src_fields + [source_fs(cfg, module)],
            enum_reg,
            str(_header_docs(cfg, module).get("source") or ""),
            _check_raises(cfg, module),
        ),
        seg["type_name"]: _pyi_doc_lines(
            seg["type_name"],
            src_fields + seg_fields,
            enum_reg,
            str(_header_docs(cfg, module).get("segment") or ""),
            _check_raises(cfg, module),
        ),
    }
    tl_t = C.composer_timeline(cfg, module).get("type_name")
    if tl_t:
        out[tl_t] = class_docstring(f"{tl_t}.")
    seg_t = seg["type_name"]
    seg_or_tl = (
        f"{seg_t} | {tl_t} | list[{seg_t}] | None"
        if tl_t
        else (f"{seg_t} | list[{seg_t}] | None")
    )
    cname = C.composer_oo(cfg, module).get("composer_type_name", "Composer")
    # gh-747: the composer's own class docstring was a fourth hand-written
    # copy of this layout. Its strings are short, but `seg_or_tl` interpolates
    # the project's type names — long ones overflow the `segments :` line, and
    # `reflow_pyi` reflows signatures, not docstring type lines.
    out[cname] = class_docstring(
        f"{cname}.",
        params=[
            ClassParam(
                f"segments : {seg_or_tl}, default None",
                ("Initial segment list.",),
            ),
            ClassParam(
                "repeat : bool, default False",
                ("Loop the sequence after the last segment.",),
            ),
            ClassParam(
                "continuous : bool, default False",
                ("Never finish; execute always returns the requested count.",),
            ),
            # gh-1499: a setting is a keyword of `__init__` like the
            # three above, and its `doc` is read on the getset beside
            # it -- this is its stub face. None of them were listed.
            *[
                ClassParam(
                    f"{st['name']} : {_setting_py_type(st)}, optional",
                    tuple(
                        (
                            ["\n".join(authored_doc_lines(str(st["doc"])))]
                            if st.get("doc")
                            else []
                        )
                        # gh-2214: the keyword is applied through the
                        # attribute's setter, so it is refused alike.
                        + [
                            f"Applied as ``{st['name']}`` is assigned, so a "
                            f"value ``{st['setter_fn']}`` refuses raises "
                            f"{cat}."
                            for cat, _ in property_raises_doc(
                                st, st["setter_fn"]
                            )
                        ]
                    ),
                )
                for st in C.composer_settings(cfg, module)
            ],
        ],
        raises=_fs_check_raises(cfg, module),
    )
    return out


def _tp_doc_c(cfg: dict, module: str, type_name: str) -> str:
    """*type_name*'s ``tp_doc`` literal: its stub class docstring's text."""
    from ._docstring import CLASS_INDENT, docstring_body

    return _build_ml_doc(
        docstring_body(type_doc_lines(cfg, module)[type_name], CLASS_INDENT)
    )


def member_doc_lines(cfg: dict, module: str) -> "dict[str, list[str]]":
    """``{member: docstring lines}`` for every callable jm writes the doc of.

    gh-2283. Keyed ``"<Type>.<method>"`` for a method and by bare name for a
    module-level factory; the lines are the stub's, delimiters and indent
    included (8 for a method, 4 for a factory). :func:`render_pyi` splices
    them, and the method table's ``ml_doc`` is derived from them by
    :func:`_ml_doc_c` -- each had been two fixed strings, a signature line at
    runtime and a sentence in the stub, describing one member twice.

    A factory's text comes from the doc engine
    (``_docstring.render_numpy_doc``): what it makes, what its discriminant
    value means when the header says (:func:`_factory_value_docs`), and that
    its keywords are the source type's.
    """
    src_t = C.composer_source(cfg, module)["type_name"]
    seg_t = C.composer_segment(cfg, module)["type_name"]
    tl_t = C.composer_timeline(cfg, module).get("type_name")
    oo = C.composer_oo(cfg, module)
    cname = oo.get("composer_type_name", "Composer")
    stream = C.composer_stream(cfg, module)

    def one(text: str) -> list[str]:
        # Wrapped HERE, so the runtime text is the stub's line for line:
        # `reflow_pyi` would otherwise wrap a long one on the stub alone.
        return summary_docstring(text, indent=8)

    def para(text: str) -> list[str]:
        # An authored paragraph, wrapped to fit the stub at a method's
        # indent; `authored_docstring` keeps each line as given.
        return textwrap.wrap(text, 79 - 8)

    # gh-2296: the backing C has ONE read position (create -> execute* ->
    # destroy, no reset), and execute, compose and every stream() iterator
    # all advance it. Each face says so, or `compose()` after a preview
    # `execute(n)` is a silently short "full sequence".
    def cursor(*others: str) -> str:
        return (
            f"Reads the {cname}'s one cursor, shared with "
            f"{' and '.join(f'``{o}``' for o in others)}: it continues "
            f"where the last read stopped, and a drained {cname} yields "
            f"nothing. Build a new {cname} to start over."
        )

    out = {
        f"{seg_t}.sum": one(f"Combine *sources* into a single {seg_t}."),
        f"{cname}.execute": authored_docstring(
            [
                "Execute for the next *n* samples.",
                "",
                *para(
                    cursor("compose()", "stream()")
                    + " A short or empty array means the sequence ended."
                ),
            ],
            8,
        ),
        f"{cname}.compose": authored_docstring(
            [
                "Compose what remains of the sequence into one array.",
                "",
                *para(
                    "On a fresh "
                    + cname
                    + " that is the full sequence; after ``execute(n)`` it "
                    "is the rest. " + cursor("execute()", "stream()")
                ),
                # The generated compose() refuses a continuous spec up
                # front: it has no end to compose to.
                "",
                "Raises",
                "------",
                "ValueError",
                "    On a continuous spec, which never ends; use",
                "    ``execute()`` or ``stream()``.",
            ],
            8,
        ),
        f"{cname}.close": one("Release native resources."),
    }
    if tl_t:
        out[f"{seg_t}.add"] = one(f"Append segments; return a {tl_t}.")
        out[f"{tl_t}.add"] = one("Append and return self.")
    if truthy(stream.get("stream")):
        # `realtime` is a SAMPLE RATE in Hz, and saying so is the whole job
        # of its entry: the natural misread (a 0.0-1.0 scale factor) is
        # silent -- 1.0 asks for one sample per second, so the first block
        # blocks for `block` seconds with no error and nothing to grep for.
        said = str(stream.get("stream_doc") or "")
        out[f"{cname}.stream"] = authored_docstring(
            authored_doc_lines(said)
            if said.strip()
            else [
                "Iterate the sequence in blocks.",
                "",
                *para(
                    cursor("execute()", "compose()")
                    + " Two live iterators interleave over one sequence."
                ),
                *(
                    [
                        "",
                        "Parameters",
                        "----------",
                        "block : int",
                        "    Samples per yielded array.",
                        *(
                            [
                                "    Left out under ``realtime``, a block "
                                "lasts",
                                (
                                    "    a set time"
                                    if isinstance(secs, str)
                                    else f"    {secs} s"
                                )
                                + ", and at most the default.",
                            ]
                            if (
                                secs := C.stream_value(rt.get("block_seconds"))
                            )
                            is not None
                            else []
                        ),
                        "realtime : float",
                        "    Sample rate in **Hz** to pace against — pass",
                        "    your ``fs`` (e.g. ``realtime=10e6``), not a",
                        "    speed multiplier. ``0`` (the default) streams",
                        "    as fast as possible.",
                    ]
                    if (rt := realtime_clock(cfg, module))
                    else []
                ),
            ],
            8,
        )
    if truthy(stream.get("to_dict")):
        out[f"{cname}.to_dict"] = one(
            "Serialise the resolved composition (repeat, continuous, "
            "segments) to a dict."
        )
    if C.composer_json(cfg, module):
        out[f"{cname}.from_json"] = one(f"Build a {cname} from a JSON spec.")
        out[f"{cname}.from_file"] = one(
            f"Build a {cname} from a JSON spec file."
        )
        out[f"{cname}.to_json"] = one("Serialise the spec as JSON.")
    disc = oo.get("discriminant")
    values = _header_docs(cfg, module).get("factories") or {}
    for fac in oo.get("factories", []):
        preset = f' with ``{disc}="{fac}"``' if disc else ""
        out[fac] = render_numpy_doc(
            DoxyBlock(
                brief=f"Return a {src_t} configured as a *{fac}* source.",
                body=[values[fac]] if values.get(fac) else [],
                params=[
                    (
                        "**kw",
                        f"Any keyword {src_t} takes{preset}; "
                        f"``help({src_t})`` lists them.",
                    )
                ],
                returns=f"The configured {src_t}.",
            ),
            fac,
            [("**kw", "Any")],
            src_t,
            indent=4,
        )
    return out


def realtime_clock(cfg: dict, module: str) -> dict:
    """The ``[module.X.composer] realtime`` table, when ``stream()`` paces.

    ``stream(realtime=)`` exists only when the table names all three clock
    functions -- ``clock_create``, ``pace`` and ``destroy`` -- because the
    iterator creates, paces and frees the clock. ``{}`` otherwise, including
    for a table naming one or two of them.

    The ONE answer to "does ``stream`` take ``realtime``": the keyword list,
    the iterator's clock fields, the includes, the runtime doc and the stub
    all ask it (gh-2283). The docs had asked whether the table was
    non-empty, so a partial table documented a keyword the call refused.

    Examples
    --------
    >>> m = {"module": {"m": {"composer": {"realtime": {"pace": "p"}}}}}
    >>> realtime_clock(m, "m")
    {}
    >>> full = {"clock_create": "c", "pace": "p", "destroy": "d"}
    >>> m["module"]["m"]["composer"]["realtime"] = full
    >>> realtime_clock(m, "m") == full
    True
    """
    rt = C.composer_stream(cfg, module).get("realtime") or {}
    if not isinstance(rt, dict):
        return {}
    named = all(rt.get(k) for k in ("clock_create", "pace", "destroy"))
    return dict(rt) if named else {}


def _ml_doc_c(cfg: dict, module: str, member: str, sig: str) -> str:
    """*member*'s ``ml_doc`` literal: *sig*, then its stub docstring's text.

    The signature line leads, as on every jm method (gh-642): a
    ``METH_VARARGS`` callable has no ``__text_signature__``, so it is the
    only place ``help()`` shows the call.
    """
    from ._docstring import docstring_body

    lines = member_doc_lines(cfg, module)[member]
    indent = len(lines[0]) - len(lines[0].lstrip())
    return _build_ml_doc([sig, "", *docstring_body(lines, indent)])


def render_pyi(cfg: dict, module: str) -> str:
    """Render a typed ``.pyi`` stub for the composer's OO surface.

    Covers the source / segment / timeline / composer types, the factories,
    and — when enabled — the JSON faces. Docstrings include defaults and enum
    choices from the manifest (gh-375)."""
    from ._stubs import (
        _NUMPY_IMPORT_LINES,
        import_head,
        party_of,
        positional_only,
    )

    src = C.composer_source(cfg, module)
    seg = C.composer_segment(cfg, module)
    oo = C.composer_oo(cfg, module)
    src_t = src["type_name"]
    seg_t = seg["type_name"]
    tl_t = C.composer_timeline(cfg, module).get("type_name")
    cname = oo.get("composer_type_name", "Composer")
    # Annotated so ranged fields render `float | tuple[float, float]`.
    src_fields = _source_fields(cfg, module)
    _owned = party_of(
        [f["_py_import"] for f in src_fields if f.get("_py_import")],
        C.project_name(cfg),
    )
    seg_fields = _segment_fields(cfg, module)
    src_sig = _pyi_field_sig(src_fields)
    seg_scalar_sig = _pyi_field_sig(seg_fields)
    has_stream = truthy(C.composer_stream(cfg, module).get("stream"))
    # gh-560: a Timeline's `__iter__` is annotated too, so Iterator is needed
    # whenever a timeline exists — not only for the composer's stream().
    typing_imports = "Any, Iterator" if (has_stream or tl_t) else "Any"

    def _extra_members(type_name: str) -> "list[str]":
        # gh-1190: a declared hand-written method needs a stub too, or a
        # type checker rejects the call that works. `args` and `returns`
        # are raw Python -- jm does not know the shape, so derives none.
        # gh-1997: `_extramethods.pyi_member`, the one stub emitter an
        # ordinary object's rows share. gh-2908: on the class the row
        # names, as the method table is.
        return [
            line
            for row in extra_methods(cfg, module)
            if (row.get("type") or cname) == type_name
            for line in _extramethods.pyi_member(row)
        ]

    # gh-2283: one definition per docstring, which the binding reads too.
    type_docs = type_doc_lines(cfg, module)
    docs = member_doc_lines(cfg, module)

    lines = [
        f"# {C.module_paths(module).leaf}.pyi — composer OO types (jm; gh-287).",
        # gh-1499: `[module.X] doc`, the module's docstring; `render_ext`
        # puts the same text in `m_doc`.
        *module_docstring_lines(cfg, module),
        # gh-2571: in isort's sections, through the one layout every stub
        # writer's imports take; the class an owned-pointer field is bound
        # from (gh-1711) is in the project's package or another one.
        *import_head(
            future=["from __future__ import annotations"],
            std=[f"from typing import {typing_imports}"],
            third=[
                "from typing_extensions import disjoint_base",
                *_NUMPY_IMPORT_LINES,
                *_owned["third"],
            ],
            first=_owned["first"],
            local=_owned["local"],
        ),
        # gh-560: every composer type is a C type with its own instance layout,
        # so it is a *disjoint base* — it cannot be combined with another such
        # base by multiple inheritance. Unlike the handle and object kinds,
        # these are Py_TPFLAGS_BASETYPE (subclassing them is a shipped feature,
        # 0.19.17), so `@final` would be a lie; `@disjoint_base` is the accurate
        # marker. It lives in typing_extensions, whose stubs mypy bundles — a
        # `.pyi` is never executed, so this adds no runtime dependency.
        "",
        "@disjoint_base",
        f"class {src_t}:",
    ]
    lines.extend(type_docs[src_t])
    lines += [
        f"    def __init__(self, {src_sig}{', ' if src_sig else ''}"
        "fs: float = ...) -> None: ...",
    ]
    # gh-560: the declared fields are real read/write getsets on the type, so
    # they belong in the stub. They were missing, and a blanket
    # `def __getattr__(self, name: str) -> Any` stood in their place — which
    # the runtime never had (no tp_getattro is emitted; fields are tp_getset).
    # That hatch told a type checker every attribute exists, which is exactly
    # what hid the omission: `synth.freq` checked fine for the wrong reason,
    # and so did `synth.frq`.
    lines += [ln for f in src_fields for ln in _pyi_field_attr(f)]
    lines.append("    fs: float")
    _gen = _source_generates(cfg, module)
    if _gen:
        # gh-1356: the same declaration the runtime rows render from.
        for m in _source_gen_members(_gen):
            # gh-2212: positional-only exactly when the row's own flags
            # take no keywords.
            args = positional_only(
                ", ".join(f"{n}: {a}" for n, a in m["params"]),
                m["flags"],
                "self",
            )
            lines.append(f"    def {m['name']}({args}) -> {m['ret']}:")
            lines += render_numpy_doc(
                m["block"],
                m["name"],
                m["params"],
                m["ret"],
                indent=8,
                raises=m["raises"],
            )
        # gh-2259: a delegated method's member, as the generator's emitter
        # writes it for the generator.
        _dctx = _source_delegated(cfg, module)
        _dlg = _dctx.get("pyi_extra_methods", "")
        if _dlg.strip():
            # gh-2212: positional-only where the source's row is, told by
            # the rows this same emitter renders onto the source type --
            # the one function the object's stub writers ask.
            from ._stubs import mark_positional_only, method_table_flags

            _member = mark_positional_only(
                "class _Src:\n" + _dlg.strip("\n"),
                {
                    "_Src": method_table_flags(
                        _dctx.get("extra_methods_pymethoddef", "")
                    )
                },
            )
            lines += _member.split("\n")[1:]
    # Feature 6 — computed read-only properties (derived in C; never stale).
    for c in _source_computed(cfg, module):
        pytype = T.scalar_py_annotation(c["type"])  # gh-2035
        # gh-1499: a documented one is a read-only property carrying its
        # `doc`, the text its getset has at runtime; an attribute cannot
        # hold one. Undocumented, it keeps the annotation it always had.
        authored = authored_doc_lines(str(c.get("doc") or ""))
        if authored:
            lines += [
                "    @property",
                f"    def {c['name']}(self) -> {pytype}:",
                *authored_docstring(authored, 8),
            ]
        else:
            lines.append(f"    {c['name']}: {pytype}")
    lines += _extra_members(src_t)
    lines += ["", "@disjoint_base", f"class {seg_t}:"]
    lines.extend(type_docs[seg_t])
    lines += [
        f"    sources: list[{src_t}]",
        # gh-560: the segment's own scalar fields are getsets too (same
        # omission as the source's above).
        *[f"    {f['name']}: {_pyi_field_type(f)}" for f in seg_fields],
        # Feature 4 — flat single-source accessors (read-only; AttributeError on
        # a multi-source segment).
        *[
            f"    {f['name']}: {_pyi_field_read_type(f)}"
            for f in _segment_flat_fields(cfg, module)
        ],
        f"    def __init__(self, {src_sig}{', ' if src_sig else ''}"
        f"{seg_scalar_sig}) -> None: ...",
        "    @classmethod",
        f"    def sum(cls, *sources: {src_t}, {seg_scalar_sig}) -> {seg_t}:",
        *docs[f"{seg_t}.sum"],
        *_extra_members(seg_t),
    ]
    if tl_t:
        lines += [
            f"    def add(self, *others: {seg_t}) -> {tl_t}:",
            *docs[f"{seg_t}.add"],
            "",
            "@disjoint_base",
            f"class {tl_t}:",
            *type_docs[tl_t],
            f"    segments: list[{seg_t}]",
            f"    def __init__(self, segments: list[{seg_t}]) -> None: ...",
            f"    def add(self, *segments: {seg_t}) -> {tl_t}:",
            *docs[f"{tl_t}.add"],
            f"    def __iter__(self) -> Iterator[{seg_t}]: ...",
            "    def __len__(self) -> int: ...",
            # gh-560: `/` — a tp_as_sequence slot takes its index positionally
            # and cannot be called by keyword, so the stub must say so.
            f"    def __getitem__(self, i: int, /) -> {seg_t}: ...",
            *_extra_members(tl_t),
        ]
    seg_or_tl = (
        f"{seg_t} | {tl_t} | list[{seg_t}] | None"
        if tl_t
        else (f"{seg_t} | list[{seg_t}] | None")
    )
    lines += [
        "",
        "@disjoint_base",
        f"class {cname}:",
        *type_docs[cname],
        f"    segments: list[{seg_t}]",
        "    repeat: bool",
        "    continuous: bool",
        *[
            # gh-1126: read/write, unlike the three above. A setting is set
            # once before the first execute(); the pair behind it is the
            # backing's own setter/getter. gh-2214: one that may refuse a
            # value is a property, so it can document what it raises.
            line
            for st in C.composer_settings(cfg, module)
            for line in (
                [
                    "    @property",
                    f"    def {st['name']}(self) -> {_setting_py_type(st)}:",
                    *_setting_doc(st, runtime=False),
                    f"    @{st['name']}.setter",
                    f"    def {st['name']}(self, value:"
                    f" {_setting_py_type(st)}) -> None: ...",
                ]
                if _setting_doc(st, runtime=False)
                else [f"    {st['name']}: {_setting_py_type(st)}"]
            )
        ],
        f"    def __init__(self, segments: {seg_or_tl} = ..., *, "
        "repeat: bool = ..., continuous: bool = ..."
        + "".join(
            f", {st['name']}: {_setting_py_type(st)} = ..."
            for st in C.composer_settings(cfg, module)
        )
        + ", **segment_kwargs"
        ") -> None: ...",
        # gh-2212: each `/` from the flags the method table registers.
        "    def execute("
        f"{positional_only('n: int', COMPOSER_FLAGS['execute'], 'self')})"
        " -> NDArray[np.complex64]:",
        *docs[f"{cname}.execute"],
        "    def compose("
        + positional_only(
            "block: int = ...", COMPOSER_FLAGS["compose"], "self"
        )
        + ") -> NDArray[np.complex64]:",
        *docs[f"{cname}.compose"],
    ]
    lines += _extra_members(cname)
    if truthy(C.composer_stream(cfg, module).get("stream")):
        rt_arg = (
            ", realtime: float = ..." if realtime_clock(cfg, module) else ""
        )
        blk = C.composer_stream(cfg, module).get("stream_block_default")
        blk = None if blk is None else C.stream_block(blk, 0)
        blk_arg = blk if isinstance(blk, int) else "..."
        lines += [
            f"    def stream(self, block: int = {blk_arg}{rt_arg})"
            " -> Iterator[NDArray[np.complex64]]:",
            *docs[f"{cname}.stream"],
        ]
    if truthy(C.composer_stream(cfg, module).get("to_dict")):
        lines += [
            "    def to_dict(self) -> dict:",
            *docs[f"{cname}.to_dict"],
        ]
    for s in C.composer_serializers(cfg, module):
        sig = "".join(
            f", {p['name']}: {_pyi_field_type(p)} = ..."
            for p in s.get("params", [])
        )
        ret = s.get("returns", "str")
        lines += [
            f"    def {s['name']}(self{sig}) -> {ret}:",
            # gh-1499: a declared `doc`, as written; `render_serializers`
            # puts the same text in the method's `ml_doc`.
            *serializer_doc_lines(s),
        ]
    # gh-2346: the borrowed-state capsule, stubbed as a handle's is (gh-794).
    _cap_pyi = C.published_capsule(cfg, module)
    if _cap_pyi:
        lines += [
            "    @property",
            "    def _capsule(self) -> Any:",
            "        "
            + docstring_literal(
                f"Borrowed `{_cap_pyi}` capsule for this composer.\n\n"
                f"        Pass it (or this object) wherever a `{_cap_pyi}`\n"
                "        capsule is accepted. It never frees the composer, and\n"
                "        it keeps this object alive; it is valid until the\n"
                "        composer is closed."
            ),
        ]
    lines += [
        "    def close(self) -> None:",
        *docs[f"{cname}.close"],
        *_gluedoc.context_pyi(cname),
    ]
    if C.composer_json(cfg, module):
        lines += [
            "    @classmethod",
            "    def from_json("
            f"{positional_only('json: str', COMPOSER_FLAGS['from_json'], 'cls')})"
            f" -> {cname}:",
            *docs[f"{cname}.from_json"],
            "    @classmethod",
            "    def from_file("
            f"{positional_only('path: str', COMPOSER_FLAGS['from_file'], 'cls')})"
            f" -> {cname}:",
            *docs[f"{cname}.from_file"],
            "    def to_json(self) -> str:",
            *docs[f"{cname}.to_json"],
        ]
    lines.append("")
    for fac in oo.get("factories", []):
        lines += [
            f"def {fac}(**kw: Any) -> {src_t}:",
            *docs[fac],
        ]
    lines.append("")
    # gh-744: the third stub producer, reflowed like the other two
    # (`_render.render_component_pyi`, `_stubs.make_module_pyi`).
    from ._stubs import prune_stub_imports

    return reflow_pyi("\n".join(prune_stub_imports(lines)))


def bridge_h(module: str, owner: "INC.Owner") -> str:
    """Where *module*'s gh-998 seam header lives, relative to the project's
    header root. The one spelling :func:`materialize` writes, the binding
    includes, `apply` syncs and :mod:`_csym` reads (gh-1694).

    >>> bridge_h("dsp.mix", {"project": {"name": "p"}})
    'dsp_mix/dsp_mix_bridge.h'

    Beside the module's own core, in every layout (gh-2427).
    """
    return INC.named_header("bridge", C.module_paths(module).cname, owner)


def _seams(cfg: dict, module: str) -> "list[tuple[str, list[str]]]":
    """``(name, prototype lines)`` for each straight-C seam
    :func:`render_bridge_h` declares, in order: the ``bridge_fn``, its
    ``bridge_error_fn``, each computed ``fn``, each field's
    ``coerce_str_fn`` (gh-1709), each owned-pointer field's four host
    functions (gh-1711) and each source / segment field's ``get_fn``
    (gh-2710) and ``set_fn`` (gh-2753), and the source's ``check_fn``
    (gh-2856) and ``fs_check_fn`` (gh-3119). Every name is an
    author-named key's value (:data:`_csym.AUTHOR_NAMED_KEYS`), declared
    because the manifest spells it -- the header and :func:`seam_fns` read
    this one list, so they cannot disagree on which names those are.

    A prototype is a property of the FUNCTION, not of the key that names
    it, so a name several keys share is declared once -- and refused when
    they would declare it differently (gh-1739): two owned-pointer fields
    naming one ``parse_fn`` with only one ``parse_why``, or one ``copy_fn``
    over two ``type`` s, used to reach the C compiler as a call that does
    not match the one declaration, far from the manifest lines at fault.

    Raises
    ------
    ValueError
        Two keys name one function and would declare different prototypes
        for it; the message names the function, both keys and both
        prototypes.
    """
    gen = _source_generates(cfg, module)
    computed = _source_computed(cfg, module)
    str_fns = _coerce_str_fns(cfg, module)
    ptr_fns = _owned_ptr_prototypes(cfg, module)
    get_fns = _get_fn_seams(cfg, module)
    set_fns = _set_fn_seams(cfg, module)
    chk = check_fn(cfg, module)
    fs_chk = fs_check_fn(cfg, module)
    if not (
        gen
        or computed
        or str_fns
        or ptr_fns
        or get_fns
        or set_fns
        or chk
        or fs_chk
    ):
        return []
    src_struct = C.composer_source(cfg, module)["struct"]
    seams: "list[_Seam]" = []
    if chk:
        # gh-2856: the whole-struct validator every write face calls.
        seams.append(
            _Seam(
                chk,
                check_fn_prototype(cfg, module),
                "`[source] check_fn`",
                _c_comment(
                    "Whether a source struct is whole: NULL, or a static "
                    "sentence raised as ValueError by every face that "
                    "writes it without a field's set_fn (check_fn, "
                    "gh-2856)."
                ),
            )
        )
    if fs_chk:
        # gh-3119: the two rates that meet as a composer is built.
        seams.append(
            _Seam(
                fs_chk,
                fs_check_fn_prototype(cfg, module),
                "`[source] fs_check_fn`",
                _c_comment(
                    "Whether a source's own stored fs (second) agrees with "
                    "its segment's (third): NULL, or a sentence raised as "
                    "ValueError when a composer is built (fs_check_fn, "
                    "gh-3119)."
                ),
            )
        )
    if gen:
        seams.append(
            _Seam(
                gen["bridge_fn"],
                f"{gen['state_type']} *{gen['bridge_fn']}("
                f"const {src_struct} *, double);",
                "`[source.generates] bridge_fn`",
                "/* Build the composed generator from a source config"
                " (source -> generator). */",
            )
        )
        if gen["bridge_error_fn"]:
            seams.append(
                _Seam(
                    gen["bridge_error_fn"],
                    f"const char *{gen['bridge_error_fn']}("
                    f"const {src_struct} *, double);",
                    "`[source.generates] bridge_error_fn`",
                    f"/* Why {gen['bridge_fn']}() refused: a reason"
                    " raised as ValueError, or NULL\n"
                    " * for none (RuntimeError). Same arguments; called"
                    " only after it returned\n"
                    " * NULL (gh-1307). */",
                )
            )
    for c in computed:
        seams.append(
            _Seam(
                c["fn"],
                f"{c['type']} {c['fn']}(const {src_struct} *);",
                f"computed property `{c['name']}` (fn)",
                f"/* Computed read-only property `{c['name']}`. */",
            )
        )
    for fn, names in str_fns.items():
        seams.append(
            _Seam(
                fn,
                f"size_t {fn}(const char *, uint8_t *, size_t,"
                " const char **);",
                f"source field {names} (coerce_str_fn)",
                # gh-1736: wrapped, since a field list is as wide as the
                # names in it (doppler's ran to 104 columns).
                _c_comment(
                    f"Read a str as the bits of {names} "
                    "(coerce_str_fn, gh-1709): out NULL sizes; "
                    "returns the bit count, or 0 with *why set on "
                    "a refusal."
                ),
            )
        )
    seams += ptr_fns
    seams += get_fns  # gh-2710
    seams += set_fns  # gh-2753
    # gh-1739: one declaration per name, and every key naming it agrees.
    first: "dict[str, _Seam]" = {}
    for s in seams:
        had = first.setdefault(s.name, s)
        if had.prototype != s.prototype:
            raise Refusal(
                f"composer `{module}`: {had.owner} and {s.owner} both name "
                f"`{s.name}`, but would declare it differently:\n"
                f"    {had.prototype}\n"
                f"    {s.prototype}\n"
                "A C function has one prototype, so every key naming it "
                "must agree on it -- the same `type` (or `object`), and "
                "the same `parse_why` -- or name a function of its own "
                "(gh-1739)."
            )
    return [
        (s.name, [*s.comment.splitlines(), s.prototype, ""])
        for s in first.values()
    ]


def _coerce_str_fns(cfg: dict, module: str) -> "dict[str, str]":
    """Each source field's ``coerce_str_fn``, mapped to the fields that name
    it (gh-1709), in field order -- one prototype per function, however many
    fields share it.

    A segment field shares the source field's key vocabulary but has no
    bytes attach to route a ``str`` through, so the key there would be read
    by nobody -- refused, as on a source field that does not coerce."""
    for f in _segment_fields(cfg, module):
        if f.get("coerce_str_fn"):
            raise ValueError(
                f"composer segment field '{f.get('name', '<unnamed>')}': "
                "`coerce_str_fn` is read only on a source field with "
                '`bytes = true` and `coerce = "bit_pattern"`.'
            )
    out: "dict[str, list[str]]" = {}
    for f in _source_fields(cfg, module):
        fn = coerce_str_fn(f)
        if fn:
            out.setdefault(fn, []).append(f"`{f['name']}`")
    return {fn: ", ".join(names) for fn, names in out.items()}


def seam_fns(cfg: dict, module: str) -> "list[str]":
    """The C functions *module*'s :func:`bridge_h` declares: the project's
    own, each named by a ``bridge_fn`` / ``bridge_error_fn`` / computed
    ``fn`` / field ``coerce_str_fn`` / field ``get_fn`` / field
    ``set_fn`` / source ``check_fn`` / ``fs_check_fn`` key, or an
    owned-pointer field's
    ``copy_fn`` / ``free_fn`` / ``parse_fn`` / ``format_fn``. jm derives none of them, whatever
    prefix their name has, so :func:`_csym.renames` does not read them as
    derived (gh-1694)."""
    return [name for name, _prototype in _seams(cfg, module)]


def render_bridge_h(cfg: dict, module: str) -> str:
    """The public header for a composer's project-written straight-C seams.

    gh-998. A composer source can hand two kinds of work back to the project as
    plain C, with no CPython in sight: ``[module.X.source.generates] bridge_fn``
    builds the composed generator from the source struct, and each
    ``[[module.X.source.computed]] fn`` derives a read-only property from it.
    jm knows both signatures exactly — the manifest names the function, and the
    return type and parameter list are derived — and it *wrote* them down, but
    only as ``extern`` lines inside the generated ``_ext.c``. No other
    translation unit could see them.

    That is the shape this repo has been burned by before: a C consumer's only
    route to a declaration jm owns is to write a second copy of it. The cost
    landed on a doppler test asserting that a composer's build path and the
    standalone one agree — it could reach only the half with a public header,
    and had to say in a comment that the other half is covered from Python
    instead.

    So the same prototypes are published here, once, and ``_ext.c`` includes
    this rather than re-declaring them. The *definitions* are untouched: they
    stay the project's hand-written straight C, which is the right split. This
    is only about where the signature is written down.

    Returns ``""`` when the source declares neither seam — the common case, and
    the reason :func:`materialize` writes no file for it.
    """
    seams = _seams(cfg, module)
    if not seams:
        return ""
    gen = _source_generates(cfg, module)

    backing = C.capsule_backing(cfg, module)
    header = C.capsule_header(cfg, module) or INC.core_include(backing, cfg)
    mp = C.module_paths(module)
    guard = f"{CSYM.upper(cfg, mp.cname)}_BRIDGE_H"

    # The struct every prototype takes, and (for the bridge) the generator
    # state it returns. Carried here rather than left to the includer: a
    # header a consumer must prepare for is one they will get wrong once.
    includes = [f'#include "{header}"']
    if gen and gen["header"] != header:
        includes.append(f'#include "{gen["header"]}"')
    # gh-1711: the header declaring an owned pointer's type.
    for _name, p in _owned_ptrs(cfg, module):
        inc = f'#include "{p.header}"'
        if p.header and inc not in includes:
            includes.append(inc)

    lines = [
        "/*",
        *_c_comment(
            f"{mp.cname}_bridge.h — straight-C seams of the `{module}`"
            " composer (generated by jm; gh-998).",
            first=" * ",
            close=False,
        ).splitlines(),
        " *",
        " * Every function declared here is written by THIS PROJECT, in plain"
        " C, and",
        " * called by the generated binding. The declarations are jm's so that"
        " there",
        " * is exactly one of each: include this header from a test, a"
        " benchmark or a",
        " * sibling component rather than re-declaring a signature jm already"
        " owns.",
        " */",
        f"#ifndef {guard}",
        f"#define {guard}",
        "",
        *includes,
        "",
        "#ifdef __cplusplus",
        'extern "C" {',
        "#endif",
        "",
    ]
    for _name, prototype in seams:
        lines += prototype
    lines += [
        "#ifdef __cplusplus",
        "}",
        "#endif",
        "",
        f"#endif /* {guard} */",
        "",
    ]
    return "\n".join(lines)


def materialize(
    cfg: dict, root: Path, module: str, project_root: "Path | None" = None
) -> None:
    """Write a composer module's generated files into *root* and wire the top
    ``CMakeLists.txt`` ``add_subdirectory``. Mirrors the capsule materializer:
    the binding / CMake / ``.pyi`` are glue the apply pass syncs onto the real
    project.

    *project_root* is the real project when *root* is apply's pristine replay
    tree: whether ``<cname>_ext_extra.c`` exists is a fact about the author's
    tree, which the replay never contains (gh-1516; ``_handle.materialize``
    takes the same argument for gh-374). It defaults to *root* for a direct
    materialize."""
    from ._init import _write

    require_scope_names(arg_scopes(cfg, module))  # gh-1525
    # gh-1703: a field's doc is its struct member's, read from the real
    # project's headers -- the replay tree holds no hand-written backing.
    cfg = resolve_field_docs(cfg, module, project_root or root)
    # gh-2259: a delegated method is documented where the generator's own
    # binding reads it, the generator's sacred header -- the real project's.
    _gen = _source_generates(cfg, module)
    if _gen and _gen["methods"]:
        from ._object import _load_doc_blocks

        _g = _gen["generator"]
        _blocks = _load_doc_blocks(project_root or root, _g, cfg)
        cfg = {**cfg, _g: {**cfg.get(_g, {}), "_doc_blocks": _blocks}}
    pkg = C.project_name(cfg)
    mp = C.module_paths(module)
    out_pkg = C.module_package_resolved(cfg, module)

    # gh-998: the project's straight-C seams, published before the binding
    # that calls them. Absent when the source declares none, so a composer
    # without a bridge or a computed property gains no file.
    _bridge_h = render_bridge_h(cfg, module)
    if _bridge_h:
        _write(
            INC.path(root, bridge_h(module, cfg)),
            _bridge_h,
        )
    _write(
        INC.src_path(root, mp.cname, cfg) / f"{mp.cname}_ext.c",
        render_ext(cfg, module, project_root or root),
    )
    _write(
        INC.src_path(root, mp.cname, cfg) / "CMakeLists.txt",
        render_cmake(cfg, module),
    )
    _write(
        root / "src" / pkg / out_pkg / f"{mp.leaf}.pyi",
        render_pyi(cfg, module),
    )
    if C._truthy(composer_cli(cfg, module).get("enabled")):
        _write(
            INC.src_path(root, mp.cname, cfg) / f"{mp.cname}_cli.c",
            render_cli(cfg, module),
        )

    # The top CMakeLists add_subdirectory (Modules sentinel), through
    # _module.run's own writer, as _capsule.materialize does (gh-1985).
    from ._libwiring import MODULES_SENTINEL, splice_cmake_component

    splice_cmake_component(
        root, pkg, mp.cname, [], sentinel=MODULES_SENTINEL, owner=cfg
    )


# ── generic JSON ser/de from the [[enum]] SSOT (gh-287) ──────────────────────


def _default_literal(f: dict) -> str:
    """A C double literal for a field's parse fallback (numeric fields)."""
    d = f.get("default", "")
    return d if d not in (None, "") else "0"


#: gh-2139: the widest integer magnitude the generated JSON face carries as a
#: JSON number -- I-JSON's interoperable range (RFC 7493, section 2.2),
#: 2**53 - 1. A double holds every integer up to 2**53, but the text
#: 9007199254740993 parses TO 2**53, so a reader that accepted 2**53 as a
#: number would read that text as its neighbour without an error: the bug
#: this bound exists to refuse. Both directions use it, so everything the
#: writer emits as a number the reader takes back exactly.
JSON_SAFE_INT = 2**53 - 1

#: The generated JSON face's reader for a number a double holds -- every
#: numeric field but a 64-bit one (:func:`_json_get`).
_JSON_NUM_C = """static double
_json_num(const cJSON *o, const char *key, double fallback)
{
    const cJSON *it = cJSON_GetObjectItemCaseSensitive(o, key);
    return cJSON_IsNumber(it) ? it->valuedouble : fallback;
}
"""


def _json_wide_names(parse_type: str) -> "tuple[str, str]":
    """``(writer, reader)``: the C helpers carrying *parse_type* exactly.

    Examples
    --------
    >>> _json_wide_names("unsigned long long")
    ('_json_ull_item', '_json_ull')
    >>> _json_wide_names("long long")
    ('_json_ll_item', '_json_ll')
    """
    tag = "ull" if parse_type.startswith("unsigned") else "ll"
    return f"_json_{tag}_item", f"_json_{tag}"


def _json_out_of_range_c(conv: str, what: str, value: str, indent: str) -> str:
    """The statement refusing *value* as out of its field's range, unended.

    The one sentence the generated JSON reader refuses a too-wide integer
    with: the 64-bit reader's, when ``strtoull`` / ``strtoll`` overflows,
    and :func:`_json_get`'s, when the field's C type cannot hold what that
    reader parsed (gh-2236). *conv* is the ``printf`` conversion of *value*;
    *what* is the C expression naming the field.

    >>> print(_json_out_of_range_c("%lld", '"n"', "_w", ""))
    PyErr_Format(PyExc_ValueError, "%s: \\"%lld\\" is out of range",
                 "n", _w);
    """
    return (
        f'{indent}PyErr_Format(PyExc_ValueError, "%s: \\"{conv}\\" is out '
        f'of range",\n'
        f"{indent}             {what}, {value});"
    )


def _json_wide_c(parse_type: str) -> str:
    """The C writer and reader for one signedness of a 64-bit integer field.

    gh-2139: cJSON's only number is a ``double``, so a JSON face that wrote
    every field through one changed a ``uint64_t`` past 2**53 on the round
    trip with no error. The writer emits a value within
    :data:`JSON_SAFE_INT` as a JSON number, which keeps every small value --
    a length, a count -- the number it always was, and anything wider as a
    decimal string. The reader takes either: a number only when it is a
    whole number within that range, since a wider one may already have been
    rounded by the parser; a string by ``strtoull`` / ``strtoll``, refusing
    junk, overflow and, for an unsigned field, a sign. A refusal raises
    ``ValueError`` naming the field (*what*, from the call site); a value
    that is neither a number nor a string keeps the field's default, as
    ``_json_num`` does for every other number.

    *parse_type* is what :func:`~just_makeit._types.wider_than_double`
    answers for the field's type, so its helper pair follows its type row.
    """
    writer, reader = _json_wide_names(parse_type)
    lim = JSON_SAFE_INT
    if parse_type.startswith("unsigned"):
        in_range = f"v <= {lim}ULL"
        d_range = f"d >= 0.0 && d <= {lim}.0"
        lo, conv, strto = "0", "%llu", "strtoull"
        sign = """        if (*s == '-') {
            PyErr_Format(PyExc_ValueError,
                         "%s: \\"%s\\" is negative, and the field is "
                         "unsigned", what, s);
            return -1;
        }
"""
        digits = "s"
    else:
        in_range = f"v >= -{lim}LL && v <= {lim}LL"
        d_range = f"d >= -{lim}.0 && d <= {lim}.0"
        lo, conv, strto = f"-{lim}", "%lld", "strtoll"
        sign = ""
        digits = "s + (*s == '-')"
    return f"""static cJSON *
{writer}({parse_type} v)
{{
    char b[24];
    if ({in_range})
        return cJSON_CreateNumber((double)v);
    snprintf(b, sizeof b, "{conv}", v);
    return cJSON_CreateString(b);
}}

static int
{reader}(const cJSON *it, const char *what, {parse_type} *v)
{{
    if (cJSON_IsNumber(it)) {{
        double d = it->valuedouble;
        if (!({d_range})
            || (double)({parse_type})d != d) {{
            PyErr_Format(PyExc_ValueError,
                         "%s: a JSON number here must be a whole number "
                         "from {lo} to {lim} (2^53 - 1), the range a "
                         "double holds exactly; write a wider value as a "
                         "decimal string", what);
            return -1;
        }}
        *v = ({parse_type})d;
    }} else if (cJSON_IsString(it)) {{
        const char *s = cJSON_GetStringValue(it);
        const char *p = {digits};
        char *end;
        {parse_type} x;
{sign}        if (*p < '0' || *p > '9') {{
            PyErr_Format(PyExc_ValueError,
                         "%s: \\"%s\\" is not a decimal integer", what, s);
            return -1;
        }}
        errno = 0;
        x = {strto}(s, &end, 10);
        if (*end) {{
            PyErr_Format(PyExc_ValueError,
                         "%s: \\"%s\\" is not a decimal integer", what, s);
            return -1;
        }}
        if (errno == ERANGE) {{
{_json_out_of_range_c("%s", "what", "s", " " * 12)}
            return -1;
        }}
        *v = x;
    }}
    return 0;
}}
"""


def _json_put(
    jobj: str, name: "str | None", ctype: str, value: str, wide: "set[str]"
) -> str:
    """The statement writing numeric *value* of *ctype* into *jobj*.

    The ONE write decision of the generated JSON face (gh-2139): member
    *name* of an object, or the next item of an array when *name* is
    ``None``. A type a double holds is a JSON number, spelled as it always
    was; a :func:`~just_makeit._types.wider_than_double` one goes through
    its exact writer, whose parse type is recorded in *wide* so the caller
    emits the helpers it calls and no other.

    Examples
    --------
    >>> used = set()
    >>> _json_put("so", "gain", "double", "src->gain", used)
    'cJSON_AddNumberToObject(so, "gain", (double)src->gain);'
    >>> _json_put("so", "n", "size_t", "x", used)
    'cJSON_AddItemToObject(so, "n", _json_ull_item((unsigned long long)x));'
    >>> sorted(used)
    ['unsigned long long']
    """
    pt = T.wider_than_double(ctype)
    if pt is None:
        if name is None:
            return (
                f"cJSON_AddItemToArray({jobj},"
                f" cJSON_CreateNumber((double){value}));"
            )
        return f'cJSON_AddNumberToObject({jobj}, "{name}", (double){value});'
    wide.add(pt)
    item = f"{_json_wide_names(pt)[0]}(({pt}){value})"
    if name is None:
        return f"cJSON_AddItemToArray({jobj}, {item});"
    return f'cJSON_AddItemToObject({jobj}, "{name}", {item});'


def _json_get(
    src: str,
    name: "str | None",
    ctype: str,
    dest: str,
    default: str,
    what: str,
    fail: str,
    wide: "set[str]",
) -> str:
    """The statement reading a number of *ctype* into *dest*, unindented.

    The ONE read decision of the generated JSON face (gh-2139), the peer of
    :func:`_json_put`: member *name* of object *src*, or the item *src*
    itself when *name* is ``None`` (a ranged pair's element). A type a
    double holds reads as it always did. A wider one reads through its
    exact reader into the parse type, starting from *default*; a refusal
    names the field (*what*) and runs *fail*, which leaves the function the
    way any other malformed record does.

    gh-2236: the parse type is wider than the field's C type wherever that
    type is narrower than 64 bits -- a ``size_t`` or a ``ptrdiff_t`` on a
    32-bit target -- so the value is converted back and compared before it
    is stored, and one the cast would change is refused with the reader's
    own range sentence (:func:`_json_out_of_range_c`). Without it
    ``"4294967296"`` passed the reader and lost its high bits in the cast.

    gh-2247: an integer type a double holds -- every one narrower than 64
    bits -- must read a whole number within its range
    (:func:`~just_makeit._types.int_limits`) before the cast, or it is
    refused with that same sentence. The cast alone accepted ``1.5`` as
    ``1``, and a value past the type is undefined behaviour in C:
    ``4294967296`` arrived in a ``uint32_t`` as ``0``. Each test is exact
    in a double: a bound of a type this narrow is, and so is the ceiling
    plus one.

    Examples
    --------
    >>> used = set()
    >>> _json_get("so", "gain", "double", "src->gain", "1.0", "", "", used)
    'src->gain = (double)_json_num(so, "gain", 1.0);'
    >>> print(_json_get("so", "k", "int8_t", "src->k", "0",
    ...                 "source field 'k' (int8_t)", "return -1;", used))
    {
        double _d = _json_num(so, "k", 0);
        if (!(_d >= (double)INT8_MIN && _d < (double)INT8_MAX + 1.0)
            || (double)(int8_t)_d != _d) {
            char _txt[32];
            snprintf(_txt, sizeof _txt, "%.17g", _d);
            PyErr_Format(PyExc_ValueError, "%s: \\"%s\\" is out of range",
                         "source field 'k' (int8_t)", _txt);
            return -1;
        }
        src->k = (int8_t)_d;
    }
    >>> print(_json_get("so", "n", "int64_t", "src->n", "0",
    ...                 "source field 'n' (int64_t)", "return -1;", used))
    {
        long long _w = (long long)0;
        if (_json_ll(cJSON_GetObjectItemCaseSensitive(so, "n"),
                     "source field 'n' (int64_t)", &_w) != 0)
            return -1;
        if ((long long)(int64_t)_w != _w) {
            PyErr_Format(PyExc_ValueError, "%s: \\"%lld\\" is out of range",
                         "source field 'n' (int64_t)", _w);
            return -1;
        }
        src->n = (int64_t)_w;
    }
    """
    pt = T.wider_than_double(ctype)
    if pt is None:
        num = (
            f"cJSON_GetNumberValue({src})"
            if name is None
            else f'_json_num({src}, "{name}", {default})'
        )
        limits = T.int_limits(ctype)
        if limits is None:
            return f"{dest} = ({ctype}){num};"
        # The range first: only then is the cast in the whole-number test
        # defined. A NaN -- a pair element that is not a number -- fails it.
        lo, hi = limits
        refuse = _json_out_of_range_c("%s", f'"{what}"', "_txt", " " * 8)
        return (
            "{\n"
            f"    double _d = {num};\n"
            f"    if (!(_d >= (double){lo} && _d < (double){hi} + 1.0)\n"
            f"        || (double)({ctype})_d != _d) {{\n"
            "        char _txt[32];\n"
            '        snprintf(_txt, sizeof _txt, "%.17g", _d);\n'
            f"{refuse}\n"
            f"        {fail}\n"
            "    }\n"
            f"    {dest} = ({ctype})_d;\n"
            "}"
        )
    wide.add(pt)
    reader = _json_wide_names(pt)[1]
    item = (
        src
        if name is None
        else f'cJSON_GetObjectItemCaseSensitive({src}, "{name}")'
    )
    conv = "%llu" if pt.startswith("unsigned") else "%lld"
    refuse = _json_out_of_range_c(conv, f'"{what}"', "_w", " " * 8)
    return (
        "{\n"
        f"    {pt} _w = ({pt}){default};\n"
        f"    if ({reader}({item},\n"
        f'{" " * (len(reader) + 9)}"{what}", &_w) != 0)\n'
        f"        {fail}\n"
        f"    if (({pt})({ctype})_w != _w) {{\n"
        f"{refuse}\n"
        f"        {fail}\n"
        "    }\n"
        f"    {dest} = ({ctype})_w;\n"
        "}"
    )


def _json_what(table: str, f: dict) -> str:
    """How a JSON refusal names field *f* of the source or segment *table*.

    >>> _json_what("source", {"name": "poly", "type": "uint64_t"})
    "source field 'poly' (uint64_t)"
    """
    return f"{table} field '{f['name']}' ({f['type']})"


def _ser_ranged(jobj: str, cobj: str, f: dict, wide: "set[str]") -> str:
    """Generic-JSON serialize for a ranged field: a [lo, hi] array when the
    field's ranged bit is set, else a plain number."""
    name, flag, ct = f["name"], f["_ranged"], f["type"]
    return (
        f"        if ({cobj}->ranged & {flag}) {{\n"
        f'            cJSON *_r = cJSON_AddArrayToObject({jobj}, "{name}");\n'
        f"            {_json_put('_r', None, ct, f'{cobj}->{name}', wide)}\n"
        f"            {_json_put('_r', None, ct, f'{cobj}->{name}_hi', wide)}\n"
        f"        }} else {{\n"
        f"            {_json_put(jobj, name, ct, f'{cobj}->{name}', wide)}\n"
        f"        }}"
    )


def _parse_ranged(
    jobj: str,
    cobj: str,
    f: dict,
    what: str,
    fail: str,
    wide: "set[str]",
) -> str:
    """Generic-JSON parse for a ranged field: a two-element [lo, hi] array sets
    the ranged bit + companion; a scalar (or absence) is the constant."""
    name, flag, ct = f["name"], f["_ranged"], f["type"]
    default = _default_literal(f)

    def _get(src: str, member: "str | None", dest: str, pad: int) -> str:
        return textwrap.indent(
            _json_get(src, member, ct, dest, default, what, fail, wide),
            " " * pad,
        )

    return (
        f"        {{\n"
        f"            const cJSON *_it ="
        f' cJSON_GetObjectItemCaseSensitive({jobj}, "{name}");\n'
        f"            if (cJSON_IsArray(_it)"
        f" && cJSON_GetArraySize(_it) == 2) {{\n"
        f"{_get('cJSON_GetArrayItem(_it, 0)', None, f'{cobj}->{name}', 16)}\n"
        f"{_get('cJSON_GetArrayItem(_it, 1)', None, f'{cobj}->{name}_hi', 16)}"
        f"\n"
        f"                {cobj}->ranged |= {flag};\n"
        f"            }} else {{\n"
        f"{_get(jobj, name, f'{cobj}->{name}', 16)}\n"
        f"            }}\n"
        f"        }}"
    )


def render_json_funcs(cfg: dict, module: str) -> str:
    """Emit a GENERIC, SSOT-driven ``to_json`` / ``from_json`` / ``from_file``
    for a composer — no hand-written wire schema, reusable by any composer
    (e.g. a future ddc composer), not just wfm.

    The schema is uniform and derived entirely from the manifest: every segment
    is ``{<segment scalar fields>, "sources": [ {<source fields>}, … ]}``; enum
    fields serialize as their SSOT string (via the generated ``_enum_*`` tables —
    one definition, no duplicated table), a ``bytes`` field as a JSON int array,
    everything else as a number -- except a value of an integer type wider
    than a double (:func:`~just_makeit._types.wider_than_double`) past
    :data:`JSON_SAFE_INT`, which is a decimal string (gh-2139). Round-trips
    by construction. Uses cJSON for robust parsing/formatting (the project
    links its json lib via ``extra_link_libs`` and exposes ``cJSON.h``)."""
    backing = C.capsule_backing(cfg, module)
    sym = CSYM.backing_stem(cfg, backing)  # gh-1685: C symbols
    src = C.composer_source(cfg, module)
    seg = C.composer_segment(cfg, module)
    oo = C.composer_oo(cfg, module)
    seg_struct = seg["struct"]
    src_struct = src["struct"]
    seg_fields = _segment_fields(cfg, module)
    src_fields = _source_fields(cfg, module)
    sources_member = seg.get("sources_member", "sources")
    count_member = seg.get("count_member", "n_sources")
    cname = oo.get("composer_type_name", "Composer")
    obj = f"{cname}Object"
    segments_fn = f"{sym}_segments"
    destroy_fn = f"{sym}_destroy"
    # gh-2139: the parse types of the 64-bit fields `_json_put` / `_json_get`
    # emitted a call for -- so exactly the helpers called are defined, and a
    # composer with none is byte-identical to before.
    wide: set[str] = set()

    # gh-1184/gh-560: freeing `[k].bits` freed ONE hardcoded member — the
    # wrong one for a source whose bytes field is named anything else, and no
    # member at all for a source with several. Every bytes field, by its own
    # declared storage, with the cast a relocated (commonly `const`) member
    # needs.
    _src_frees = [
        "free({}segs[j].{}[k].{});".format(
            "(void *)" if buffer_is_relocated(f) else "",
            sources_member,
            buffer_members(f)[0],
        )
        for f in src_fields
        if truthy(f.get("bytes"))
    ] + [
        # gh-1711: a parsed owned pointer has no other owner either.
        "{0.free_fn}(({0.ctype})segs[j].{1}[k].{0.member});".format(
            owned_ptr(cfg, f), sources_member
        )
        for f in src_fields
        if _field_is_owned_ptr(f)
    ]

    def _free_src_bytes(indent: str) -> str:
        """The whole ``if (…) for (…) free(…)`` teardown, or nothing.

        Three shapes rather than one because all three had to be right and
        only one of them was: a source with NO bytes field emitted a free of a
        member the struct does not have, a source with a bytes field under
        another name freed the wrong member, and a source with several freed
        only the first. The single-statement form is kept for the one-field
        case so a project that already had exactly that sees no churn.
        """
        if not _src_frees:
            # Not just an empty statement: returning "" here would leave the
            # template's own indent behind as a whitespace-only line, which a
            # generated project's C formatter then reports as jm's drift. The
            # caller interpolates this immediately before `free(segs…)`, so an
            # empty string collapses the line entirely.
            return ""
        head = (
            f"if (segs[j].{sources_member})\n{indent}    "
            f"for (size_t k = 0; k < segs[j].{count_member}; k++)"
        )
        if len(_src_frees) == 1:
            out = f"{head}\n{indent}        {_src_frees[0]}"
        else:
            body = f"\n{indent}        ".join(_src_frees)
            out = f"{head} {{\n{indent}        {body}\n{indent}    }}"
        return f"{out}\n{indent}"

    # ── to_json: serialize one source object ──
    src_ser = []
    for f in src_fields:
        n = f["name"]
        if truthy(f.get("complex")):
            continue  # complex streams aren't generic-JSON serializable
        if f.get("enum"):
            e = f["enum"]
            src_ser.append(
                f'        cJSON_AddStringToObject(so, "{n}", '
                f"{_enumc.name_expr(e, f'src->{n}', C.enums(cfg))});"
            )
        elif truthy(f.get("bytes")):
            # gh-1184: `src->bits` / `src->n_bits` were HARDCODED here, so a
            # bytes field under any other name emitted C referring to members
            # the struct does not have. That is gh-560's bug, still live in
            # this emitter after the deep-copy one was fixed — which is the
            # argument for `buffer_members` existing at all.
            _p, _l = buffer_members(f)
            # gh-2718: a NULL pointer with a length is a GENERATED member,
            # which the record has no spelling for; a field naming `get_fn`
            # writes the bits it renders, so the field is kept, and the
            # record reads back as the same bits. Without one there is no
            # read of it, and it is left out as before.
            _gen = ""
            if get_fn(f):
                _render = _bytes_render_c(
                    f,
                    "src",
                    "fs",
                    "_g",
                    "/* out of memory: left out, as cJSON's own are */",
                    "/* the count changed: nothing faithful to write */",
                    "            ",
                )
                _gen = f""" else if (src->{_l}) {{
{_render}
            if (_g) {{
                cJSON *ba = cJSON_AddArrayToObject(so, "{n}");
                for (size_t bi = 0; bi < _g_n; bi++)
                    cJSON_AddItemToArray(ba, cJSON_CreateNumber(_g[bi]));
                free(_g);
            }}
        }}"""
            src_ser.append(f"""        if (src->{_p} && src->{_l}) {{
            cJSON *ba = cJSON_AddArrayToObject(so, "{n}");
            for (size_t bi = 0; bi < src->{_l}; bi++)
                cJSON_AddItemToArray(ba, cJSON_CreateNumber(src->{_p}[bi]));
        }}{_gen}""")
        elif _field_is_owned_ptr(f):
            # gh-1711: the host's text form, nested as JSON when it is JSON
            # (so a record reads as one document), else kept as a string.
            # `format_fn` returns NULL only when out of memory, which every
            # other cJSON allocation here already treats the same way.
            op = owned_ptr(cfg, f)
            src_ser.append(f"""        if (src->{op.member}) {{
            char *_t = {op.format_fn}(src->{op.member});
            if (_t) {{
                cJSON *_j = cJSON_Parse(_t);
                if (_j)
                    cJSON_AddItemToObject(so, "{n}", _j);
                else
                    cJSON_AddStringToObject(so, "{n}", _t);
                free(_t);
            }}
        }}""")
        elif f.get("_ranged"):
            src_ser.append(_ser_ranged("so", "src", f, wide))
        else:
            src_ser.append(
                f"        {_json_put('so', n, f['type'], f'src->{n}', wide)}"
            )
    src_ser_s = "\n".join(src_ser)
    # gh-2718: a bytes `get_fn` renders at the segment's rate, so the
    # source's record is handed it -- and only then, so a record without
    # one is unchanged.
    _src_gen = any(truthy(f.get("bytes")) and get_fn(f) for f in src_fields)
    src_fs_param = ", double fs" if _src_gen else ""
    src_fs_arg = ", g->fs" if _src_gen else ""

    def _seg_enum_name(f: dict) -> str:
        return _enumc.name_expr(f["enum"], "g->" + f["name"], C.enums(cfg))

    for f in seg_fields:
        if not f.get("enum"):
            _one_real_number(f, module, "JSON face (`[module.X.json]`)")

    seg_ser = "\n".join(
        _ser_ranged("sj", "g", f, wide)
        if f.get("_ranged")
        else (
            f'        cJSON_AddStringToObject(sj, "{f["name"]}", '
            f"{_seg_enum_name(f)});"
            if f.get("enum")
            else "        "
            + _json_put("sj", f["name"], f["type"], f"g->{f['name']}", wide)
        )
        for f in seg_fields
    )

    # ── from_json: parse one source object into *src ──
    src_parse = []
    for f in src_fields:
        n = f["name"]
        if truthy(f.get("complex")):
            continue  # complex streams aren't generic-JSON serializable
        if f.get("enum"):
            e = f["enum"]
            _find = _enumc.symbols("", e)[0]
            src_parse.append(f"""        {{
            const char *_s = cJSON_GetStringValue(
                cJSON_GetObjectItemCaseSensitive(so, "{n}"));
            int _v = {_find}(_enum_{e}, _s ? _s : "{f.get("default", "")}");
            src->{n} = _v < 0 ? 0 : _v;
        }}""")
        elif truthy(f.get("bytes")):
            # gh-1184: the load half had the same hardcoded `bits`/`n_bits`
            # the store half did, so a round trip through JSON wrote one
            # field's array back into another's members.
            _bp, _bl = buffer_members(f)
            # gh-2247: each element by the one integer read, so 256 or 1.5
            # is refused naming the field rather than cast into a byte.
            elem = textwrap.indent(
                _json_get(
                    "_e",
                    None,
                    "uint8_t",
                    "_buf[_k]",
                    "0",
                    _json_what(
                        "source", {**f, "type": f.get("type", "bytes")}
                    ),
                    "{ free(_buf); return -1; }",
                    wide,
                ),
                " " * 20,
            )
            if is_bit_pattern(f):
                # gh-2696: a bit array reads a bit per element, refused
                # with the sentence the Python faces use.
                elem += f"""
                    if (_buf[_k] > 1) {{
{bit_refusal_c(f'"{n}"', "_k", "_buf[_k]", " " * 24)}
                        free(_buf);
                        return -1;
                    }}"""
            src_parse.append(f"""        {{
            const cJSON *_b = cJSON_GetObjectItemCaseSensitive(so, "{n}");
            if (cJSON_IsArray(_b) && cJSON_GetArraySize(_b) > 0) {{
                size_t _nb = (size_t)cJSON_GetArraySize(_b);
                uint8_t *_buf = (uint8_t *)malloc(_nb);
                if (!_buf) return -1;
                size_t _k = 0;
                const cJSON *_e = NULL;
                cJSON_ArrayForEach(_e, _b) {{
{elem}
                    _k++;
                }}
                src->{_bp} = _buf;
                src->{_bl} = _nb;
            }}
        }}""")
        elif _field_is_owned_ptr(f):
            # gh-1711: either spelling the serializer writes. A present value
            # the host refuses fails the whole record, as a malformed one
            # would, rather than building a different source in silence.
            op = owned_ptr(cfg, f)
            src_parse.append(f"""        {{
            const cJSON *_o = cJSON_GetObjectItemCaseSensitive(so, "{n}");
            if (_o && !cJSON_IsNull(_o)) {{
                char *_t = cJSON_IsString(_o) ? NULL
                                              : cJSON_PrintUnformatted(_o);
                const char *_s = _t ? _t : cJSON_GetStringValue(_o);
                src->{op.member} = _s ? {_owned_ptr_parse_call(op, "_s", "why")} : NULL;
                free(_t);
                if (!src->{op.member})
                    return -1;
            }}
        }}""")
        elif f.get("_ranged"):
            src_parse.append(
                _parse_ranged(
                    "so", "src", f, _json_what("source", f), "return -1;", wide
                )
            )
        else:
            src_parse.append(
                textwrap.indent(
                    _json_get(
                        "so",
                        n,
                        f["type"],
                        f"src->{n}",
                        _default_literal(f),
                        _json_what("source", f),
                        "return -1;",
                        wide,
                    ),
                    " " * 8,
                )
            )
    src_parse_s = "\n".join(src_parse)
    # gh-2856: the record's source, whole, before the composer is built
    # from it. A sentence is raised by `from_json` / `from_file` (the
    # factory keeps a raised exception), and the record's teardown frees
    # what this source parsed.
    src_check = check_c(cfg, module, "src", "return -1;")
    # gh-1735: a `parse_why` reader's sentence is raised by `from_json` /
    # `from_file`, so the record threads a `const char **why` from them down
    # to the call -- and only then, so a record without one is unchanged.
    # gh-1755: `create_why` threads the same parameter, to the create call,
    # so the record takes it when either switch is on -- and the source
    # parser only when a reader of its own consumes it.
    src_why = any(op.parse_why for _n, op in _owned_ptrs(cfg, module))
    rec_create_why = create_why(cfg, module)
    rec_why = src_why or rec_create_why
    src_why_param = f", {WHY_C_PARAM}" if src_why else ""
    why_param = f", {WHY_C_PARAM}" if rec_why else ""
    why_arg = ", why" if src_why else ""
    rec_create = _create_call(
        cfg, module, "segs, n, repeat, continuous", "why"
    )
    why_decl = f"\n    {WHY_DECL}" if rec_why else ""
    why_ref = f", {WHY_C_ARG}" if rec_why else ""
    why_pass = f", {WHY_LOCAL}" if rec_why else ""
    wrap_param = ", const char *why" if rec_why else ""
    wrap_raise = reason_raise_c(
        'PyErr_SetString(PyExc_ValueError, "invalid composer spec");\n',
        "why" if rec_why else "",
    )

    seg_parse = "\n".join(
        _parse_ranged(
            "sj", "sg", f, _json_what("segment", f), "goto fail;", wide
        )
        if f.get("_ranged")
        else (
            f"""        {{
            const char *_s = cJSON_GetStringValue(
                cJSON_GetObjectItemCaseSensitive(sj, "{f["name"]}"));
            int _v = {_enumc.symbols("", f["enum"])[0]}(_enum_{f["enum"]},
                _s ? _s : "{f.get("default", "")}");
            sg->{f["name"]} = _v < 0 ? 0 : _v;
        }}"""
            if f.get("enum")
            else textwrap.indent(
                _json_get(
                    "sj",
                    f["name"],
                    f["type"],
                    f"sg->{f['name']}",
                    _default_literal(f),
                    _json_what("segment", f),
                    "goto fail;",
                    wide,
                ),
                " " * 8,
            )
        )
        for f in seg_fields
    )

    # gh-2139: a 64-bit field's reader raises the ValueError that names it,
    # so the factory keeps that exception rather than replacing it with the
    # generic one. gh-2247: so does every integer read (`_json_get`), and a
    # bytes element, so it is kept whatever the fields; the 64-bit helpers
    # are still emitted only with such a field.
    wide_c = ""
    if wide:
        wide_c = "\n#include <errno.h>\n\n" + "\n".join(
            _json_wide_c(pt) for pt in sorted(wide, reverse=True)
        )
    # A field the reader refused has raised already; Ctrl-C may be pending.
    keep_raised = pending_error_c("return NULL;")

    text = f"""/* ── generic SSOT-driven JSON (de)serialization ── */
{_JSON_NUM_C}{wide_c}
static void
_json_add_source(cJSON *so, const {src_struct} *src{src_fs_param})
{{
{src_ser_s}
}}

static int
_json_parse_source(const cJSON *so, {src_struct} *src{src_why_param})
{{
    memset(src, 0, sizeof(*src));
{src_parse_s}
{src_check}    return 0;
}}

static PyObject *
{cname}_to_json({obj} *self, PyObject *Py_UNUSED(ignored))
{{
    if (self->destroyed) {{
        PyErr_SetString(PyExc_RuntimeError, "composer already closed");
        return NULL;
    }}
    size_t n;
    int repeat = 0, continuous = 0;
    const {seg_struct} *segs =
        {segments_fn}(self->state, &n, &repeat, &continuous);
    cJSON *root = cJSON_CreateObject();
    if (!root) return PyErr_NoMemory();
    cJSON_AddStringToObject(root, "version", "{module}-1");
    cJSON_AddBoolToObject(root, "repeat", repeat != 0);
    cJSON_AddBoolToObject(root, "continuous", continuous != 0);
    cJSON *arr = cJSON_AddArrayToObject(root, "segments");
    for (size_t i = 0; i < n; i++) {{
        const {seg_struct} *g = &segs[i];
        cJSON *sj = cJSON_CreateObject();
{seg_ser}
        cJSON *srcarr = cJSON_AddArrayToObject(sj, "sources");
        for (size_t k = 0; k < g->{count_member}; k++) {{
            cJSON *so = cJSON_CreateObject();
            _json_add_source(so, &g->{sources_member}[k]{src_fs_arg});
            cJSON_AddItemToArray(srcarr, so);
        }}
        cJSON_AddItemToArray(arr, sj);
    }}
    char *txt = cJSON_Print(root);
    cJSON_Delete(root);
    if (!txt) return PyErr_NoMemory();
    PyObject *s = PyUnicode_FromString(txt);
    free(txt);
    return s;
}}

/* Build a composer state from a parsed JSON root (NULL on error). */
static {sym}_state_t *
_{backing}_from_root(cJSON *root{why_param})
{{
    const cJSON *arr = cJSON_GetObjectItemCaseSensitive(root, "segments");
    if (!cJSON_IsArray(arr) || cJSON_GetArraySize(arr) == 0)
        return NULL;
    int repeat = cJSON_IsTrue(
        cJSON_GetObjectItemCaseSensitive(root, "repeat"));
    int continuous = cJSON_IsTrue(
        cJSON_GetObjectItemCaseSensitive(root, "continuous"));
    size_t n = (size_t)cJSON_GetArraySize(arr);
    {seg_struct} *segs = ({seg_struct} *)calloc(n, sizeof(*segs));
    if (!segs) return NULL;
    size_t i = 0;
    const cJSON *sj = NULL;
    cJSON_ArrayForEach(sj, arr) {{
        {seg_struct} *sg = &segs[i];
        const cJSON *srcarr = cJSON_GetObjectItemCaseSensitive(sj, "sources");
        if (!cJSON_IsArray(srcarr) || cJSON_GetArraySize(srcarr) == 0)
            goto fail;
        size_t ns = (size_t)cJSON_GetArraySize(srcarr);
        {src_struct} *srcs = ({src_struct} *)calloc(ns, sizeof(*srcs));
        if (!srcs) goto fail;
        sg->{sources_member} = srcs;
        sg->{count_member} = ns;
        size_t k = 0;
        const cJSON *so = NULL;
        cJSON_ArrayForEach(so, srcarr) {{
            if (_json_parse_source(so, &srcs[k]{why_arg}) != 0) goto fail;
            k++;
        }}
{seg_parse}
        i++;
    }}
    {{
        {sym}_state_t *st = {rec_create};
        for (size_t j = 0; j < n; j++) {{
            {_free_src_bytes("            ")}free(segs[j].{sources_member});
        }}
        free(segs);
        return st;
    }}
fail:
    for (size_t j = 0; j <= i && j < n; j++) {{
        {_free_src_bytes("        ")}free(segs[j].{sources_member});
    }}
    free(segs);
    return NULL;
}}

static PyObject *
_{cname}_wrap_state(PyTypeObject *type, {sym}_state_t *st{wrap_param})
{{
    if (!st) {{
{keep_raised}{wrap_raise}        return NULL;
    }}
    {obj} *self = ({obj} *)type->tp_alloc(type, 0);
    if (!self) {{
        {destroy_fn}(st);
        return NULL;
    }}
    self->state = st;
    self->destroyed = 0;
    return (PyObject *)self;
}}

static PyObject *
{cname}_from_json(PyObject *cls, PyObject *args)
{{
    const char *json;{why_decl}
    if (!PyArg_ParseTuple(args, "s", &json))
        return NULL;
    cJSON *root = cJSON_Parse(json);
    if (!root) {{
        PyErr_SetString(PyExc_ValueError, "could not parse JSON");
        return NULL;
    }}
    {sym}_state_t *st = _{backing}_from_root(root{why_ref});
    cJSON_Delete(root);
    return _{cname}_wrap_state((PyTypeObject *)cls, st{why_pass}); /* cls: subclass round-trips */
}}

static PyObject *
{cname}_from_file(PyObject *cls, PyObject *args)
{{
    PyObject *pathobj;{why_decl}
    if (!PyArg_ParseTuple(args, "O&", PyUnicode_FSConverter, &pathobj))
        return NULL;
    FILE *fp = fopen(PyBytes_AS_STRING(pathobj), "rb");
    Py_DECREF(pathobj);
    if (!fp) {{
        PyErr_SetFromErrno(PyExc_OSError);
        return NULL;
    }}
    fseek(fp, 0, SEEK_END);
    long len = ftell(fp);
    if (len < 0) {{ fclose(fp); PyErr_SetFromErrno(PyExc_OSError); return NULL; }}
    rewind(fp);
    char *buf = (char *)malloc((size_t)len + 1);
    if (!buf) {{ fclose(fp); return PyErr_NoMemory(); }}
    size_t rd = fread(buf, 1, (size_t)len, fp);
    fclose(fp);
    buf[rd] = '\\0';
    cJSON *root = cJSON_Parse(buf);
    free(buf);
    if (!root) {{
        PyErr_SetString(PyExc_ValueError, "could not parse JSON file");
        return NULL;
    }}
    {sym}_state_t *st = _{backing}_from_root(root{why_ref});
    cJSON_Delete(root);
    return _{cname}_wrap_state((PyTypeObject *)cls, st{why_pass}); /* cls: subclass round-trips */
}}
"""
    # gh-2139: a composer whose every plain number is a 64-bit field calls
    # `_json_num` nowhere, and an uncalled static is -Wunused-function
    # (gh-1863's rule, by asking the finished text).
    return _drop_uncalled(text, _JSON_NUM_C, "_json_num")


# ── generic composer CLI (c face, gh-287 — retires a hand-written wfmgen) ─────


def composer_cli(cfg: dict, module: str) -> dict:
    """Return the composer's ``[module.X.cli]`` table (opt-in c-face CLI).

    A composer with ``[module.X.cli] enabled = true`` gets a generated
    standalone C command-line tool: source/segment-field flags (enum flags
    validated against the ``[[enum]]`` SSOT), ``--from-file`` (JSON spec via the
    backing parser), and the ``jm app`` output axes (``--sample_type`` /
    ``--file-type`` / ``--endian``). Generic — reusable by any composer."""
    return dict(cfg.get("module", {}).get(module, {}).get("cli", {}))


def cli_name(cfg: dict, module: str) -> str:
    """:func:`cli_program`'s name before its collision check: the one
    spelling of the default, which :func:`_targets.emitted` counts too."""
    name = composer_cli(cfg, module).get("name")
    return name or f"{C.module_paths(module).cname}_cli"


def cli_program(cfg: dict, module: str) -> str:
    """The CMake target (and program) name of *module*'s c-face CLI.

    ``[module.X.cli] name`` when given, else ``<cname>_cli`` -- the stem of
    the ``<cname>_cli.c`` it builds (gh-2863). The default was the module
    id, which is the module's own extension target (its cname,
    ``_capsule.extension_cmake``), so every CLI declared without a
    ``name`` was a second target of that name and cmake refused to
    configure (CMP0002). A target name is global, so a ``name`` that jm
    also emits elsewhere is refused here, through the one count of what jm
    emits (:func:`_targets.collisions`).

    Raises
    ------
    Refusal
        The name is a target jm already emits for this project.

    Examples
    --------
    >>> cfg = {"project": {"name": "p"},
    ...        "module": {"win": {"kind": "composer",
    ...                           "cli": {"enabled": True}}}}
    >>> cli_program(cfg, "win")
    'win_cli'
    >>> cfg["module"]["win"]["cli"]["name"] = "wingen"
    >>> cli_program(cfg, "win")
    'wingen'
    """
    from . import _targets

    prog = cli_name(cfg, module)
    if prog in _targets.collisions(cfg):
        raise Refusal(
            f"[module.{module}.cli] name = {prog!r} is a CMake target jm "
            "already emits for this project, and a target name is global: "
            "cmake would refuse to configure it (CMP0002). Name the program "
            "something else, or drop `name` for the default "
            f"`{C.module_paths(module).cname}_cli` (gh-2863)."
        )
    return prog


def _cli_enum_flag(f: dict, enums: dict) -> "tuple[str, str]":
    """An enum field's ``--<name>`` flag on the generated CLI.

    gh-2140: the one treatment for a source and a segment enum field. The
    segment loop had none and read the field as a number -- ``int gap =
    (int)auto;`` does not compile, and ``--gap off`` was
    ``strtoull("off")``, 0 -- while the source branch kept its own copy of
    the lookup, which stored a constant-bound enum's position (gh-1450) and,
    for a field with no default, refused every run that named no choice.

    The local holds the field's C value, starting at the manifest default
    as every face spells it (`_enumc.default_c`). The flag's text is looked
    up through `_enumc.validate_c`, the one choice-string emitter (gh-1026),
    whose command-line refusal is ``<prog>: --<name>: invalid choice '<s>'
    (choices: ...)`` and exit 2. The caller assigns the local to the struct
    member.

    Parameters
    ----------
    f : dict
        The source or segment field row; it declares ``enum``.
    enums : dict
        The ``[[enum]]`` registry, `_config.enums`.

    Returns
    -------
    tuple of str
        The local's declaration and the flag's ``else if`` argv case.

    Examples
    --------
    >>> decl, case = _cli_enum_flag(
    ...     {"name": "gap", "type": "int", "enum": "gap", "default": "off"},
    ...     {"gap": ["auto", "off"]})
    >>> decl
    '    int gap = 1;'
    >>> "_enumfind(_enum_gap, _s)" in case, "gap = _v;" in case
    (True, True)
    """
    n, e = f["name"], f["enum"]
    decl = f"    int {n} = {_enumc.default_c(e, f.get('default', ''), enums)};"
    check = _enumc.validate_c(
        n,
        e,
        enums,
        src="_s",
        result="_v",
        fail="return 2;",
        cli_flag=n,
        indent="            ",
    )
    case = (
        f'        else if (!strcmp(a, "--{n}") && i+1<argc) {{\n'
        "            const char *_s = argv[++i];\n"
        f"{check}\n"
        f"            {n} = _v;\n"
        "        }"
    )
    return decl, case


def render_cli(cfg: dict, module: str) -> str:
    """Render a generic c-face composer CLI (a `main()`), reusing jm app's
    output-axes machinery (`jm_convert_block`/`jm_write_block`) and the SSOT
    enum tables for choice-flag validation — so no hand-written enum tables."""
    from . import _app

    backing = C.capsule_backing(cfg, module)
    sym = CSYM.backing_stem(cfg, backing)  # gh-1685: C symbols
    header = C.capsule_header(cfg, module) or INC.core_include(backing, cfg)
    src = C.composer_source(cfg, module)
    seg = C.composer_segment(cfg, module)
    src_struct, seg_struct = src["struct"], seg["struct"]
    src_fields = list(src.get("fields", []))
    seg_fields = list(seg.get("fields", []))
    sources_member = seg.get("sources_member", "sources")
    count_member = seg.get("count_member", "n_sources")
    execute_fn = f"{sym}_execute"
    destroy_fn = f"{sym}_destroy"
    from_file_fn = (
        cfg.get("module", {})
        .get(module, {})
        .get("json", {})
        .get("from_file_fn", f"{sym}_from_file")
    )
    # gh-1706: a `from_file_why` reader takes a trailing `const char **why`,
    # so the C face must pass one -- and prints it, the CLI's form of the
    # reason the Python factory raises.
    file_why = json_why(cfg, module)["from_file"]
    # gh-1755: under `create_why` the flag path's create fills the same
    # `why` the `--from-file` reader does.
    cli_create_why = create_why(cfg, module)
    cli_why = file_why or cli_create_why
    why_decl = "\n    const char *why = NULL;" if cli_why else ""
    from_file_args = "from_file, &why" if file_why else "from_file"
    cli_create = _create_call(
        cfg, module, "&seg, 1, repeat, continuous", "&why"
    )
    no_composer = (
        'fprintf(stderr, "%s\\n", why ? why : "failed to build composer");'
        if cli_why
        else 'fprintf(stderr, "failed to build composer\\n");'
    )
    sample_types = " ".join(_app._SAMPLE_TYPES)

    # per-field flag decls (defaults), argv parse cases, struct assembly.
    enums = C.enums(cfg)
    decls, parse, assign = [], [], []
    for f in src_fields:
        n = f["name"]
        if truthy(f.get("complex")):
            continue  # complex streams can't cross a generated CLI flag
        if _field_is_enum(f):
            decl, case = _cli_enum_flag(f, enums)  # gh-2140
            decls.append(decl)
            parse.append(case)
            assign.append(f"        src.{n} = {n};")
        elif _field_is_owned_ptr(f):
            # gh-1711: the text form, through the host's parser; freed after
            # create, which deep-copies it like a bytes buffer.
            op = owned_ptr(cfg, f)
            decls.append(f"    const char *{n} = NULL;")
            parse.append(
                f'        else if (!strcmp(a, "--{n}") && i+1<argc) {n} = argv[++i];'
            )
            # gh-1735: under `parse_why` the refusal prints the host's
            # sentence, the CLI's form of the reason Python raises.
            call = _owned_ptr_parse_call(op, n, WHY_C_ARG)
            if op.parse_why:
                assign.append(f"""    if ({n}) {{
        {WHY_DECL}
        src.{op.member} = {call};
        if (!src.{op.member}) {{
            fprintf(stderr, "bad --{n} %s: %s\\n", {n},
                    {WHY_LOCAL} ? {WHY_LOCAL} : "{op.parse_fn} refused the text");
            return 2;
        }}
    }}""")
                continue
            assign.append(f"""    if ({n}) {{
        src.{op.member} = {call};
        if (!src.{op.member}) {{
            fprintf(stderr, "bad --{n} %s\\n", {n});
            return 2;
        }}
    }}""")
        elif truthy(f.get("bytes")):
            # gh-1184: and the c-face CLI, the third copy of the same pair.
            _cp, _cl = buffer_members(f)
            decls.append(f"    const char *{n} = NULL;")
            parse.append(
                f'        else if (!strcmp(a, "--{n}") && i+1<argc) {n} = argv[++i];'
            )
            _hfn = coerce_str_fn(f)
            if _hfn:
                # gh-1709: the flag is text, so it is read by the project's
                # grammar -- the one the Python face's str goes through --
                # and a refusal exits with its reason, as a bad enum does.
                assign.append(f"""    if ({n}) {{
        const char *_why = NULL;
        size_t _k = {_hfn}({n}, NULL, 0, &_why);
        uint8_t *_b = _k ? (uint8_t *)malloc(_k) : NULL;
        if (_k && _b) {{ _why = NULL; _k = {_hfn}({n}, _b, _k, &_why); }}
        if (!_k || !_b) {{
            fprintf(stderr, "bad --{n}: %s\\n",
                    _why ? _why : "{_hfn}() refused the text");
            free(_b);
            return 2;
        }}
        src.{_cp} = _b; src.{_cl} = _k;
    }}""")
                continue
            # gh-2706: the flag is read by the grammar the Python face's str
            # is (`bit_text_c`), so `--bits 0xA` is the four bits
            # `bits="0xA"` is, and a refused character is worded alike.
            # gh-2701: a plain field's flag reads 0/1 digits and refuses any
            # other character, whatever its siblings declare -- it dropped
            # them, so "01x1" read as 011; the hex spelling is bit_pattern's.
            hex_ok = int(is_bit_pattern(f))
            assign.append(f"""    if ({n}) {{
        size_t _ln = strlen({n}), _k = 0, _at = 0;
        const char *_reason = NULL;
        uint8_t *_b = (uint8_t *)malloc(_ln ? 4 * _ln : 1);
        if (!_b) {{
            fprintf(stderr, "out of memory\\n");
            return 1;
        }}
        if (!{BIT_TEXT_FN}({n}, _ln, {hex_ok}, _b, &_k, &_at,
                          &_reason)) {{
            fprintf(stderr, "bad --{n}: {BIT_TEXT_REFUSAL}\\n", _at,
                    (unsigned char){n}[_at], _reason);
            free(_b);
            return 2;
        }}
        src.{_cp} = _b; src.{_cl} = _k;
    }}""")
        else:
            ct = f["type"]
            dflt = f.get("default", "0")
            decls.append(f"    {ct} {n} = ({ct}){dflt};")
            # gh-2225: read whole and range-checked, or refused (exit 2).
            conv = _app.cli_number_c(ct, n, "argv[++i]", base=0)
            parse.append(
                f'        else if (!strcmp(a, "--{n}") && i+1<argc) {n} = {conv};'
            )
            assign.append(f"        src.{n} = {n};")

    seg_decls, seg_parse, seg_assign = [], [], []
    for f in seg_fields:
        n, ct = f["name"], f["type"]
        if _field_is_enum(f):
            # gh-2140: a choice, as a source enum field is -- not a number.
            decl, case = _cli_enum_flag(f, enums)
            seg_decls.append(decl)
            seg_parse.append(case)
            seg_assign.append(f"        seg.{n} = {n};")
            continue
        _one_real_number(f, module, "generated CLI (`[module.X.cli]`)")
        dflt = f.get("default", "0")
        seg_decls.append(f"    {ct} {n} = ({ct}){dflt};")
        conv = _app.cli_number_c(ct, n, "argv[++i]", base=0)  # gh-2225
        seg_parse.append(
            f'        else if (!strcmp(a, "--{n}") && i+1<argc) {n} = {conv};'
        )
        seg_assign.append(f"        seg.{n} = {n};")

    decls_s = "\n".join(decls + seg_decls)
    parse_s = "\n".join(parse + seg_parse)
    # gh-2225: the checked number parsers those flags call, and only those
    # -- a composer whose flags are all enums or buffers carries none.
    number_helpers = _app.cli_number_helpers(parse_s)
    if number_helpers:
        number_helpers = "\n" + number_helpers
    # gh-2706: the one bit grammar, dropped below if no flag reads it.
    bit_grammar_c = bit_text_c()
    number_helpers += "\n" + bit_grammar_c
    assign_s = "\n".join(assign)
    seg_assign_s = "\n".join(seg_assign)
    # The flag path mallocs each bytes field's buffer; <backing>_create
    # deep-copies it, so free our copy after create — keeps the tool
    # Valgrind-clean (constant even under --continuous). gh-2718: by the
    # member the flag wrote (`buffer_members`, with a relocated member's
    # cast), as every other site frees it -- this freed `src.<name>`, which
    # for a `c_ptr` field is the enclosing struct, not the pointer.
    bytes_free = "".join(
        "        free({}src.{});\n".format(
            "(void *)" if buffer_is_relocated(f) else "",
            buffer_members(f)[0],
        )
        for f in src_fields
        if truthy(f.get("bytes"))
    ) + "".join(
        "        {0.free_fn}(({0.ctype})src.{0.member});\n".format(
            owned_ptr(cfg, f)
        )
        for f in src_fields
        if _field_is_owned_ptr(f)
    )

    # gh-2856: the flags' source, whole, before `create` -- refused with
    # the sentence and exit 2, as a bad flag is; and the sources a
    # `--from-file` reader built, which jm sees only in the state.
    flag_check = check_c(
        cfg,
        module,
        "&src",
        textwrap.dedent(bytes_free) + "return 2;",
        "        ",
        c_face=True,
    )
    file_check = ""
    if flag_check:
        file_check = "        if (c)\n" + _check_state_c(
            cfg,
            module,
            "c",
            f"{destroy_fn}(c);\nreturn 2;",
            "            ",
            c_face=True,
        )
    # gh-1583: the include of a jm header is spelled by the layout.
    _common_h = INC.include("clib_common.h", cfg)
    # gh-1709: a field's coerce_str_fn is declared by the bridge header, the
    # one place a seam's prototype is written -- and so are an owned
    # pointer's parse_fn and free_fn, which --<name> calls (gh-1711).
    bridge_inc = (
        f'#include "{INC.include(bridge_h(module, cfg), cfg)}"\n'
        if _coerce_str_fns(cfg, module)
        or _owned_ptrs(cfg, module)
        or check_fn(cfg, module)  # gh-2856
        else ""
    )
    # The sample-type block is `jm app`'s, and carries the layout's include
    # slot; left unfilled, `apply` refuses to write this file at all.
    sample_type_c = R.render(_app._SAMPLE_TYPE_C, INC.ctx_slots(cfg))
    # gh-1736: wrapped, since the module name sets its width.
    banner = _c_comment(
        f"{module}_cli.c — generic composer command-line tool"
        " (generated by jm; gh-287).",
        first=" * ",
        close=False,
    )
    text = f"""/*
{banner}
 *
 * Build a composer from source/segment-field flags or a JSON spec
 * (--from-file), then stream samples in the chosen wire format. Enum flags are
 * validated against the [[enum]] SSOT; no hand-written enum tables.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include "{_common_h}"

#include "{header}"
{bridge_inc}
{sample_type_c}
{_app._WRITE_BLOCK_C}
{render_enum_tables(cfg, module, decoded=[])}
static int
_st_index(const char *s)
{{
    static const char *const t[] = {{ {", ".join('"' + x + '"' for x in _app._SAMPLE_TYPES)}, NULL }};
    for (int i = 0; t[i]; i++) if (!strcmp(s, t[i])) return i;
    return -1;
}}

static void
usage(const char *prog)
{{
    fprintf(stderr,
        "usage: %s [--<field> V ...] [--from-file SPEC.json]\\n"
        "          [--sample_type {sample_types}] [--file-type raw|csv]\\n"
        "          [--endian le|be] [--out FILE] [--repeat] [--continuous]\\n",
        prog);
}}
{number_helpers}
int
main(int argc, char **argv)
{{
    const char *from_file = NULL, *out_path = NULL;
    int st = 0, ft = 0, en = 0, repeat = 0, continuous = 0;
{decls_s}
    for (int i = 1; i < argc; i++) {{
        const char *a = argv[i];
        if (!strcmp(a, "--from-file") && i+1<argc) from_file = argv[++i];
        else if (!strcmp(a, "--out") && i+1<argc) out_path = argv[++i];
        else if (!strcmp(a, "--repeat")) repeat = 1;
        else if (!strcmp(a, "--continuous")) continuous = 1;
        else if (!strcmp(a, "--sample_type") && i+1<argc) {{
            st = _st_index(argv[++i]);
            if (st < 0) {{ usage(argv[0]); return 2; }}
        }}
        else if (!strcmp(a, "--file-type") && i+1<argc)
            ft = !strcmp(argv[++i], "csv") ? 1 : 0;
        else if (!strcmp(a, "--endian") && i+1<argc)
            en = !strcmp(argv[++i], "be") ? 1 : 0;
        else if (!strcmp(a, "-h") || !strcmp(a, "--help")) {{ usage(argv[0]); return 0; }}
{parse_s}
        else {{ fprintf(stderr, "unknown arg %s\\n", a); usage(argv[0]); return 2; }}
    }}

    {sym}_state_t *c;{why_decl}
    if (from_file) {{
        c = {from_file_fn}({from_file_args});
{file_check}    }} else {{
        {src_struct} src;
        memset(&src, 0, sizeof src);
{assign_s}
{flag_check}        {seg_struct} seg;
        memset(&seg, 0, sizeof seg);
        seg.{sources_member} = &src;
        seg.{count_member} = 1;
{seg_assign_s}
        c = {cli_create};
{bytes_free}    }}
    if (!c) {{ {no_composer} return 1; }}

    FILE *out = out_path ? fopen(out_path, "wb") : stdout;
    if (!out) {{ perror("fopen"); {destroy_fn}(c); return 1; }}

    float _Complex buf[4096];
    unsigned char bytes[4096 * 16];
    size_t n;
    while ((n = {execute_fn}(c, buf, 4096)) > 0) {{
        jm_write_block(out, buf, n, st, en, ft, bytes);
        if (n < 4096) break;
    }}
    if (out != stdout) fclose(out);
    {destroy_fn}(c);
    return 0;
}}
"""
    # gh-1863: the lookup only where some emitted flag parser uses it, and
    # the bit grammar only where some bytes field's flag reads it.
    text = _drop_uncalled(text, bit_grammar_c, BIT_TEXT_FN)
    return _drop_lookup_if_uncalled(text, cfg, module, decoded=[])
