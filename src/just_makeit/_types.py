"""
_types.py — C type system for just-makeit.

Defines _CTYPE_META (the canonical type registry), derived lookup tables,
and all type-query helper functions used throughout the code generator.
"""

from __future__ import annotations

import ast as _ast
import math as _math
import re as _re
import struct as _struct
from collections.abc import Iterable

from ._keys import truthy


# Shared to_py lambdas reused across fixed-width integer groups.
def _TO_PY_LONG(v):
    return f"PyLong_FromLong((long){v})"


def _TO_PY_LLONG(v):
    return f"PyLong_FromLongLong((long long){v})"


def _TO_PY_ULONG(v):
    return f"PyLong_FromUnsignedLong((unsigned long){v})"


def _TO_PY_ULLONG(v):
    return f"PyLong_FromUnsignedLongLong((unsigned long long){v})"


def _fwint(
    ctype,
    fmt,
    parse_type,
    parse_zero,
    np_type,
    to_py,
    zero="0",
    narrow=False,
    index="",
):
    """Build a fixed-width integer _CTYPE_META entry.

    Every row carries ``limits``, the ``<stdint.h>`` macros naming its
    range, derived from the spelling (``int8_t`` -> ``INT8_MIN`` /
    ``INT8_MAX``, ``size_t`` -> ``SIZE_MAX``, an unsigned type's floor
    ``0``). A generated command line refuses a flag outside them (gh-2225,
    `_app.cli_number_c`), since it parses every integer through a
    ``long long``.

    *narrow* says the C type holds fewer values than *parse_type*, so a value
    the parse accepts can still be out of range for *ctype*: the row then
    also carries ``bounds``, the same pair. The binding refuses a value
    outside them before the cast (gh-2144,
    `_context._parse.scalar_narrow_c`). A cast alone wraps: ``int8_t`` given
    300 arrived as 44.

    *index* names the CPython function that converts an exact ``int`` into
    *parse_type*, CHECKED, for a type no checked PyArg format char parses
    (gh-2220). The row then parses the argument as an object (*fmt* ``O``)
    and carries ``index``, that function. The binding converts through
    ``PyNumber_Index`` and it, then compares the result with the maximum
    ``limits`` names before the cast -- *parse_type* can be wider than the
    type, as ``unsigned long long`` is than a 32-bit ``size_t`` (gh-2258)
    -- and refuses a value outside ``limits`` with ``OverflowError``
    (`_context._parse.scalar_parse_c` / ``scalar_arg_c``).

    ``limits`` is the row's one range declaration: ``bounds``, ``index``'s
    maximum and :func:`int_limits` all read it, so no reader spells a range
    from the type's name a second time.
    """
    row = {
        "kind": "int",
        "fmt": fmt,
        "zero": zero,
        "py_zero": "0",
        "py_one": "1",
        "py_type": np_type,
        "parse_type": parse_type,
        "parse_zero": parse_zero,
        "to_c": lambda n, t=ctype: f"({t}){n}_raw",
        "to_py": to_py,
    }
    stem = ctype[: -len("_t")].upper()
    floor = "0" if np_type.startswith("np.uint") else f"{stem}_MIN"
    row["limits"] = (floor, f"{stem}_MAX")
    if narrow:
        row["bounds"] = row["limits"]
    if index:
        row["index"] = index
    return row


_CTYPE_META: dict[str, dict] = {
    # ── Floating point ────────────────────────────────────────────────────────
    "double": {
        "kind": "float",
        "fmt": "d",
        "zero": "0.0",
        "py_zero": "0.0",
        "py_one": "1.0",
        "py_type": "np.float64",
        "to_py": lambda v: f"PyFloat_FromDouble({v})",
    },
    "float": {
        "kind": "float",
        "fmt": "f",
        "zero": "0.0f",
        "py_zero": "0.0",
        "py_one": "1.0",
        "py_type": "np.float32",
        "to_py": lambda v: f"PyFloat_FromDouble((double){v})",
    },
    # ── Integers ──────────────────────────────────────────────────────────────
    "int": {
        "kind": "int",
        "fmt": "i",
        "zero": "0",
        "py_zero": "0",
        "py_one": "1",
        "py_type": "np.int32",
        "to_py": _TO_PY_LONG,
        # gh-2225: what `_fwint` derives for a fixed-width row; `int` is
        # named by <limits.h> and `bool` holds 0 and 1.
        "limits": ("INT_MIN", "INT_MAX"),
    },
    "bool": {
        "kind": "int",
        "fmt": "p",
        "zero": "0",
        "py_zero": "False",
        "py_one": "True",
        "py_type": "np.bool_",
        "limits": ("0", "1"),
        "parse_type": "int",
        "parse_zero": "0",
        "to_c": lambda n: f"(int){n}_raw",
        "to_py": lambda v: f"PyBool_FromLong((long)({v}))",
    },
    # Fixed-width signed
    "int8_t": _fwint(
        "int8_t", "i", "int", "0", "np.int8", _TO_PY_LONG, narrow=True
    ),
    "int16_t": _fwint(
        "int16_t", "i", "int", "0", "np.int16", _TO_PY_LONG, narrow=True
    ),
    # gh-2269: `L`, as `uint32_t` below, never `l`: a C `long` is 32 bits
    # on Windows, so a value past `int32_t` was refused by CPython's own
    # "too large to convert to C long" before the range check could say
    # "out of range for int32_t [lo, hi]" -- one message per platform.
    "int32_t": _fwint(
        "int32_t",
        "L",
        "long long",
        "0LL",
        "np.int32",
        _TO_PY_LONG,
        narrow=True,
    ),
    "int64_t": _fwint(
        "int64_t", "L", "long long", "0LL", "np.int64", _TO_PY_LLONG
    ),
    # Fixed-width unsigned. gh-2144: a narrow one parses with a CHECKED
    # signed format char, never a masking one (`I`, `k`): a mask wraps the
    # value before any range check can see it, so `uint8_t` given 2**32 + 5
    # arrived as 5, and `uint32_t` given -1 as 4294967295 on a 32-bit
    # `long`. `i` keeps the four bytes `I` wrote; `L` holds every
    # `uint32_t` on every platform, which `l` does not on Windows.
    "uint8_t": _fwint(
        "uint8_t",
        "i",
        "int",
        "0",
        "np.uint8",
        _TO_PY_ULONG,
        "0U",
        narrow=True,
    ),
    "uint16_t": _fwint(
        "uint16_t",
        "i",
        "int",
        "0",
        "np.uint16",
        _TO_PY_ULONG,
        "0U",
        narrow=True,
    ),
    "uint32_t": _fwint(
        "uint32_t",
        "L",
        "long long",
        "0LL",
        "np.uint32",
        _TO_PY_ULONG,
        "0U",
        narrow=True,
    ),
    # gh-2220: no checked unsigned 64-bit format char exists -- `K` masks,
    # so -1 arrived as 2**64 - 1 and 2**64 as 0 -- so these two parse an
    # object (`O`) and convert it through `PyNumber_Index` and the checked
    # `PyLong_AsUnsignedLongLong`. `__index__` is also what takes a numpy
    # integer, which `K` refused before Python 3.14.
    "uint64_t": _fwint(
        "uint64_t",
        "O",
        "unsigned long long",
        "0ULL",
        "np.uint64",
        _TO_PY_ULLONG,
        "0U",
        index="PyLong_AsUnsignedLongLong",
    ),
    "size_t": _fwint(
        "size_t",
        "O",
        "unsigned long long",
        "0ULL",
        "np.uintp",
        _TO_PY_ULLONG,
        "0",
        index="PyLong_AsUnsignedLongLong",
    ),
    "ptrdiff_t": _fwint(
        "ptrdiff_t", "L", "long long", "0LL", "np.intp", _TO_PY_LLONG, "0"
    ),
    # ── C99 complex — parsed via Py_complex (format "D"), then cast. ──────────
    "float _Complex": {
        "kind": "complex",
        "fmt": "D",
        "zero": "0.0f + 0.0f * I",
        "py_zero": "0j",
        "py_one": "(1+0j)",
        "py_type": "np.complex64",
        "parse_type": "Py_complex",
        "parse_zero": "{0.0, 0.0}",
        "to_c": lambda n: f"(float){n}_raw.real + (float){n}_raw.imag * I",
        "to_py": lambda v: (
            f"PyComplex_FromDoubles((double)crealf({v}), (double)cimagf({v}))"
        ),
    },
    "double _Complex": {
        "kind": "complex",
        "fmt": "D",
        "zero": "0.0 + 0.0 * I",
        "py_zero": "0j",
        "py_one": "(1+0j)",
        "py_type": "np.complex128",
        "parse_type": "Py_complex",
        "parse_zero": "{0.0, 0.0}",
        "to_c": lambda n: f"{n}_raw.real + {n}_raw.imag * I",
        "to_py": lambda v: f"PyComplex_FromDoubles(creal({v}), cimag({v}))",
    },
    "long double _Complex": {
        "kind": "complex",
        "fmt": "D",
        "zero": "0.0L + 0.0L * I",
        "py_zero": "0j",
        "py_one": "(1+0j)",
        "py_type": "np.clongdouble",
        "parse_type": "Py_complex",
        "parse_zero": "{0.0, 0.0}",
        "to_c": lambda n: (
            f"(long double){n}_raw.real + (long double){n}_raw.imag * I"
        ),
        "to_py": lambda v: (
            f"PyComplex_FromDoubles((double)creall({v}), (double)cimagl({v}))"
        ),
    },
    # ── String — an init param, a method / function param or return; never
    # an object's step() type, as a scalar or as a T[] element: its kind is
    # in _STEP_REFUSED_KINDS (gh-1884). Nor a state field (_STATE_REFUSED).
    "const char *": {
        "kind": "str",
        "fmt": "s",
        "zero": "NULL",
        "py_type": "str",
        "to_c": lambda n: n,
        "to_py": lambda v: f"PyUnicode_FromString({v})",
    },
}

SUPPORTED_TYPES: frozenset[str] = frozenset(_CTYPE_META)

#: Spellings a binding coerces without a :data:`_CTYPE_META` row.
#:
#: These are Python-shaped inputs, not C types, so there is no format char,
#: zero literal or numpy dtype to register — the generated glue drives them
#: through a converter instead (``PyUnicode_FSConverter`` for ``path``,
#: gh-515/gh-623; the opaque-bytes coercion for ``bytes``, gh-565). They are
#: **manifest-only**: the CLI front-ends reject all four spellings on
#: ``--init-param``, so a project reaches them by declaring the type in
#: ``just-makeit.toml``.
#:
#: Named here rather than left as scattered ``ctype == "path"`` comparisons
#: because :func:`_config._usable_ctype` has to answer "would a binding
#: exist for this?" and a validator that did not know about them would reject
#: every project gh-515 was written for. Scoped deliberately to the sites that
#: validator covers — component ``init_params`` and the ``params`` /
#: ``arg_type`` of methods and module functions. Other surfaces carry their
#: own vocabulary (``_handle`` accepts ``string`` on a create-arg), and
#: folding those in here without checking each one is how a registry starts
#: claiming more than it knows.
PSEUDO_TYPES: frozenset[str] = frozenset({"path", "bytes"})

# gh-595: natural C spellings that are NOT manifest keys, mapped to the key a
# user reaching for them almost certainly wants, and why. The width-varying
# integer spellings are deliberately absent from _CTYPE_META — a generated
# binding's PyArg format char has to match an exact width — so the hint steers
# to the fixed-width equivalent rather than registering an ambiguous type. The
# `complex` entries catch the spelling an author reaches for first. jm emits
# and stores `_Complex` everywhere (gh-1246); `complex` is a <complex.h> macro
# that does not exist in C++, so it must never reach generated code.
_WIDTH_NOTE = "has a platform-dependent width"
_SPELLING_NOTE = "is the display form; jm stores the `_Complex` spelling"
_RETURN_TYPE_HINTS: dict[str, tuple[str, str]] = {
    "char": ("int8_t", _WIDTH_NOTE),
    # gh-1180: the array form is a different question from the scalar one and
    # wants a different answer. `char[]` is reached for by someone who wants a
    # BYTE BUFFER or TEXT, not an array of platform-signedness integers, and
    # the old message listed the supported set without saying which of them
    # stood in — "shortened this from an experiment to a read" is the
    # downstream's own description of what a hint is worth here.
    "char[]": (
        "uint8_t[]",
        'is a byte buffer; for text OUT, declare `out_type = "str"` on a '
        "`variable_output` function and jm returns a str",
    ),
    "short": ("int16_t", _WIDTH_NOTE),
    "long": ("int64_t", _WIDTH_NOTE),
    "long long": ("int64_t", _WIDTH_NOTE),
    "unsigned": ("uint32_t", _WIDTH_NOTE),
    "unsigned char": ("uint8_t", _WIDTH_NOTE),
    "unsigned short": ("uint16_t", _WIDTH_NOTE),
    "unsigned int": ("uint32_t", _WIDTH_NOTE),
    "unsigned long": ("uint64_t", _WIDTH_NOTE),
    "unsigned long long": ("uint64_t", _WIDTH_NOTE),
    "ssize_t": ("ptrdiff_t", _WIDTH_NOTE),
    "intptr_t": ("ptrdiff_t", _WIDTH_NOTE),
    "intp": ("ptrdiff_t", _WIDTH_NOTE),
    "str": ("const char *", "is a Python type, not a C one"),
    "char *": ("const char *", "must be const in a return position"),
    "float complex": ("float _Complex", _SPELLING_NOTE),
    "double complex": ("double _Complex", _SPELLING_NOTE),
    "long double complex": ("long double _Complex", _SPELLING_NOTE),
}


#: A C numeric literal and its type suffix, split. Anchored at both ends and
#: requiring the value to be numeric, so an identifier default (an enum
#: constant such as ``DP_MODE_NORMAL``) does not match and cannot have its
#: trailing ``L`` eaten as a suffix.
_C_NUMERIC_LITERAL = _re.compile(
    r"""^\s*
        (?P<value>
            [+-]?
            (?: 0[xX][0-9a-fA-F]+
              | (?: \d+\.?\d* | \.\d+ ) (?: [eE][+-]?\d+ )?
            )
        )
        (?P<suffix>[uUlLfF]*)
        \s*$""",
    _re.VERBOSE,
)


_C_NUMBER = r"(?:0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
#: gh-1561: the complex literals jm can restate in Python -- ``re``,
#: ``im * I`` and ``re + im * I`` / ``re - im * I``, each number carrying any
#: C suffix. jm's own zero (``0.0 + 0.0 * I``) is the third form. Each group
#: keeps its number's suffix, which C reads (gh-1946): ``0.1f`` is a
#: ``float`` constant.
_C_COMPLEX_LITERAL = _re.compile(
    rf"""^\s*(?:
        (?P<re>[+-]?{_C_NUMBER}[uUlLfF]*)\s*(?P<sign>[+-])\s*
            (?P<im>{_C_NUMBER}[uUlLfF]*)\s*\*\s*I
      | (?P<im_only>[+-]?{_C_NUMBER}[uUlLfF]*)\s*\*\s*I
      | (?P<re_only>[+-]?{_C_NUMBER}[uUlLfF]*)
    )\s*$""",
    _re.VERBOSE,
)


def _py_number(text: str) -> "str | None":
    """A C numeric literal's Python spelling, or ``None`` when it has none.

    gh-1946. The value without its suffix is already Python for every form
    but one: an integer with a leading ``0`` is OCTAL in C (``010`` is 8)
    and a SyntaxError in Python, which spells the same value ``0o10``.
    ``None`` when *text* is not a numeric literal at all, and for an octal
    with a digit octal does not have (``08``), which C rejects as well.

    >>> [_py_number(t) for t in ("0.1L", "5ULL", "0x1Fu", "-017", "00")]
    ['0.1', '5', '0x1F', '-0o17', '00']
    >>> _py_number("08") is None, _py_number("M_PI") is None
    (True, True)
    """
    m = _C_NUMERIC_LITERAL.match(text)
    if not m:
        return None
    value = m.group("value")
    body = value.lstrip("+-")
    if not (body.isdigit() and body[0] == "0" and body.strip("0")):
        return value
    if body.strip("01234567"):
        return None
    return f"{value[: len(value) - len(body)]}0o{body.lstrip('0')}"


#: The numpy dtypes of a C type whose storage is IEEE binary32. A value
#: assigned to one rounds to single precision, and its getter widens what
#: was stored, so that rounded value is what Python is handed back.
_BINARY32_PY_TYPES = ("np.float32", "np.complex64")


def _binary32(x: float) -> float:
    """*x* rounded to the nearest binary32, as a Python float.

    Past binary32's range the nearest is an infinity, which is what an IEEE
    conversion gives.
    """
    try:
        return float(_struct.unpack("f", _struct.pack("f", x))[0])
    except OverflowError:
        return _math.copysign(_math.inf, x)


def _readings(text: str) -> "tuple[int | float, int | float] | None":
    """Python's and C's reading of a numeric literal; ``None`` if not one.

    The first is the value of its Python spelling (:func:`_py_number`),
    read by Python itself. The second is C's: the same, except that an
    ``f`` suffix makes a floating literal a ``float`` constant, rounded to
    binary32 wherever it is assigned -- ``0.1f`` into a ``double`` holds
    0.10000000149011612 (gh-1946).

    >>> _readings("010"), _readings("0x10u"), _readings("2.")
    ((8, 8), (16, 16), (2.0, 2.0))
    >>> _readings("0.5f"), _readings("0.1f")
    ((0.5, 0.5), (0.1, 0.10000000149011612))
    """
    py = _py_number(text)
    if py is None:
        return None
    value = _ast.literal_eval(py)
    suffix = _C_NUMERIC_LITERAL.match(text).group("suffix")  # type: ignore[union-attr]
    if isinstance(value, float) and "f" in suffix.lower():
        return value, _binary32(value)
    return value, value


def c_literal_value(text: str) -> "int | float | None":
    """The value C gives a numeric literal, or ``None`` when it is not one.

    An integer literal is an ``int`` and anything with a point or an
    exponent a ``float``, as in C; an ``f`` suffix rounds the float to
    binary32, as C does.

    >>> c_literal_value("010"), c_literal_value("0x10u"), c_literal_value("2.")
    (8, 16, 2.0)
    >>> c_literal_value("1e3L"), c_literal_value("0.1f")
    (1000.0, 0.10000000149011612)
    >>> c_literal_value("hann") is None
    True
    """
    readings = _readings(text)
    return None if readings is None else readings[1]


def _complex_readings(default: str) -> "tuple[complex, complex] | None":
    """Python's and C's reading of a complex *default* (see :func:`_readings`).

    ``None`` when it is not a complex literal, and for one with a part that
    is no number (an octal ``08``).
    """
    m = _C_COMPLEX_LITERAL.match(default)
    if not m:
        return None
    zero = (0.0, 0.0)
    if m.group("re_only") is not None:
        re_, im = _readings(m.group("re_only")), zero
    elif m.group("im_only") is not None:
        re_, im = zero, _readings(m.group("im_only"))
    else:
        re_, im = _readings(m.group("re")), _readings(m.group("im"))
        if im is not None and m.group("sign") == "-":
            im = (-im[0], -im[1])
    if re_ is None or im is None:
        return None
    return complex(re_[0], im[0]), complex(re_[1], im[1])


def _complex_default(default: str) -> "complex | None":
    """A complex *default*'s value as C reads it, or ``None`` if not one."""
    readings = _complex_readings(default)
    return None if readings is None else readings[1]


def complex_default_py(default: str) -> "str | None":
    """A complex *default*'s Python literal, or ``None`` when it is not one.

    gh-1561. There was no single answer to "what is this complex default":
    :func:`default_type_error` accepted only a bare real number (so jm refused
    its own zero, ``0.0 + 0.0 * I``, when the CLI supplied it for an init-param
    with no default), and both ``_py_default`` peers returned ``0j`` for EVERY
    complex default -- a declared ``1.5`` compiled as 1.5 in C and read as
    ``0j`` in the stub, the docstring and the generated test. This is the
    one parser; each of those faces asks it.

    The literal is Python's own ``repr`` of the value, so it is valid Python
    and zero stays ``0j``, byte-identical to what every face emitted before.
    It is the value as WRITTEN, suffixes aside; a field type whose storage a
    suffix changes is :func:`field_default_py`'s business.

    Examples
    --------
    >>> complex_default_py("0.0 + 0.0 * I"), complex_default_py("0.0f + 0.0f * I")
    ('0j', '0j')
    >>> complex_default_py("1.5"), complex_default_py("2.0 * I")
    ('(1.5+0j)', '2j')
    >>> complex_default_py("1.0 - 0.5f * I"), complex_default_py("-3")
    ('(1-0.5j)', '(-3+0j)')
    >>> complex_default_py("017 + 0x1 * I")
    '(15+1j)'
    >>> complex_default_py("CPLX_ONE") is None
    True
    """
    readings = _complex_readings(default)
    return None if readings is None else repr(readings[0])


def parse_seed(ctype: str, default: str, default_raw: str = "") -> str:
    """The initializer of a ``parse_type`` scalar's ``<name>_raw`` local.

    The binding parses into ``<parse_type> <name>_raw`` and converts from
    it, so the declared default has to seed that local: PyArg leaves an
    omitted keyword's local untouched. gh-1561: this was written twice, and
    for ``Py_complex`` -- a STRUCT, so it takes ``{re, im}``, never a
    complex expression -- the two copies were wrong in opposite ways. The
    init-param one emitted the default verbatim (``Py_complex z_raw = 0.0 +
    0.0 * I;``, which does not compile), and the state-driven one dropped
    every declared default for the struct's zero, so an omitted keyword
    silently read 0.

    gh-1946: the parts are C's reading of the literal, so an omitted keyword
    seeds what ``reset()`` assigns -- ``0.1f`` is a ``float`` constant in a
    ``double _Complex`` field too.

    gh-2747: a scalar parsed straight into its own type (``double``, with
    no ``parse_type``) is seeded the same way, its zero the type's
    ``zero``: the one reading of ``default`` beside ``default_raw`` for
    every scalar init param, which a composer source's ``fs`` reads too.

    Examples
    --------
    >>> parse_seed("size_t", "16"), parse_seed("size_t", "", "N_MAX")
    ('16', 'N_MAX')
    >>> parse_seed("double", "", "G_FS"), parse_seed("double", "")
    ('G_FS', '0.0')
    >>> parse_seed("double _Complex", ""), parse_seed("double _Complex", "0.0 + 0.0 * I")
    ('{0.0, 0.0}', '{0.0, 0.0}')
    >>> parse_seed("double _Complex", "1.0 - 0.5 * I")
    '{1.0, -0.5}'
    >>> parse_seed("double _Complex", "0.1f")
    '{0.10000000149011612, 0.0}'
    >>> parse_seed("float _Complex", "", "CPLX_ONE")
    '{crealf(CPLX_ONE), cimagf(CPLX_ONE)}'
    """
    meta = _CTYPE_META[ctype]
    zero = meta["parse_zero"] if "parse_zero" in meta else meta["zero"]
    if not zero.startswith("{"):
        return default_raw or default or zero
    c_text = default_raw or default
    if not c_text.strip():
        return zero
    value = None if default_raw else _complex_default(default)
    if value is not None:
        return f"{{{value.real!r}, {value.imag!r}}}"
    # A C constant: C evaluates it, jm only splits it into the struct.
    f = "f" if ctype.startswith("float") else ("l" if "long" in ctype else "")
    return f"{{creal{f}({c_text}), cimag{f}({c_text})}}"


def strip_c_literal_suffix(default: str) -> str:
    """A C numeric literal's Python spelling: the value without its suffix.

    ``"0U"`` -> ``"0"``, ``"5ULL"`` -> ``"5"``, ``"0.1L"`` -> ``"0.1"``, and
    an octal ``"010"`` -> ``"0o10"`` (gh-1946), the one form whose value text
    Python reads differently. Anything that is not a numeric literal is
    returned untouched, so an identifier default keeps every character of its
    name.

    gh-1043: this existed three times over — `_app._py_default` got it right
    while `_context/_types._py_default` and `_stubs._py_default_stub` returned
    the C literal unchanged for the integer bucket, so every unsigned state
    field put the C literal ``0U`` into the generated constructor example in
    both the `.pyi` and the runtime docstring. ``0U`` is not Python, and the
    `.pyi` copy is a hard *collection* error for a downstream running
    ``pytest --doctest-glob='*.pyi'``. One implementation, three callers.

    gh-1946: the float bucket was the copy left. Both ``_py_default`` peers
    stripped only ``f``/``F`` there, so ``0.1L`` reached the generated test,
    the stub and its doctest verbatim -- a SyntaxError in all three.
    :func:`field_default_py` asks this function now.

    >>> [strip_c_literal_suffix(t) for t in ("0U", "1.5f", "0.1L", "010")]
    ['0', '1.5', '0.1', '0o10']
    """
    py = _py_number(default)
    return py if py is not None else default.strip()


def _store(ctype: str, value: "int | float | complex") -> "float | complex":
    """What a float- or complex-kind *ctype* field holds once *value* is
    assigned: binary32 where the type stores one, else the value."""
    meta = _CTYPE_META[ctype]
    single = meta["py_type"] in _BINARY32_PY_TYPES
    if meta["kind"] == "complex":
        z = complex(value)
        return complex(_binary32(z.real), _binary32(z.imag)) if single else z
    return _binary32(float(value)) if single else float(value)


def field_default_py(ctype: str, default: str) -> str:
    """A float- or complex-kind field's Python spelling of a literal default.

    gh-1946. The declared value is ONE value with two spellings, and this is
    the Python one: what the stub's signature says, what the generated test
    and the doctest pass to the constructor, and what the test compares the
    getter against. It is the default as written, through
    :func:`strip_c_literal_suffix` (or :func:`complex_default_py`), with
    ``.0`` appended to a decimal integer so it reads as the float it is --
    unless C's reading stores something different in this field, which only
    an ``f`` suffix in a double-precision field does: ``0.1f`` into a
    ``double`` holds 0.10000000149011612, and that is then the spelling. In
    a ``float`` field the two readings store the same binary32, so the
    written value stays.

    A hex or octal integer keeps its integer spelling: Python passes it to a
    float parameter as C converts it, and appending ``.0`` to ``0x10`` made
    ``0x10.0``, a SyntaxError.

    Examples
    --------
    >>> [field_default_py("double", t) for t in ("2", "0.1L", "1e-3", "0x10")]
    ['2.0', '0.1', '1e-3', '0x10']
    >>> field_default_py("float", "0.1f"), field_default_py("double", "0.1f")
    ('0.1', '0.10000000149011612')
    >>> field_default_py("double _Complex", "1.0 - 0.5f * I")
    '(1-0.5j)'
    """
    if _CTYPE_META[ctype]["kind"] == "complex":
        readings: "tuple | None" = _complex_readings(default)
        text = complex_default_py(default) or ""
    else:
        readings = _readings(default)
        text = strip_c_literal_suffix(default)
        if text.lstrip("+-").isdigit():
            text += ".0"
    if readings is None:
        return text
    held = _store(ctype, readings[1])
    return text if _store(ctype, readings[0]) == held else repr(held)


def held_default_py(ctype: str, default: str) -> "str | None":
    """What a *ctype* getter returns once *default* is assigned, as its repr.

    gh-1947. The doctest a stub writes after ``>>> obj.get_z()`` must be
    what the getter prints, and that is not always the declared literal: a
    ``float _Complex`` given ``0.1`` stores ``(float)0.1`` in each part, so
    its getter returns ``(0.10000000149011612+0j)`` and a doctest expecting
    ``(0.1+0j)`` fails on a fresh scaffold. gh-1883 fixed that rounding on
    the C and Python TEST faces; this is the same rule for the doctest face.

    The value is C's reading of the literal (:func:`c_literal_value`),
    stored as the type stores it -- rounded to binary32 where the type holds
    one (:data:`_BINARY32_PY_TYPES`, read off the vocabulary). The rounding
    models C's conversion of the literal's double value, which is exact for
    every default jm writes and every short decimal; it could differ from a
    literal parsed straight to single precision only for a decimal lying
    within one double ulp of a binary32 tie.

    ``None`` when jm cannot know the value: a C constant (``M_PI``), a
    ``const char *``, a type outside the vocabulary, or an integer type
    given a value that is not an integer.

    Examples
    --------
    >>> held_default_py("float _Complex", "0.1")
    '(0.10000000149011612+0j)'
    >>> held_default_py("double _Complex", "0.1 - 0.5 * I")
    '(0.1-0.5j)'
    >>> held_default_py("float", "0.1L"), held_default_py("double", "0.1L")
    ('0.10000000149011612', '0.1')
    >>> held_default_py("uint32_t", "017U"), held_default_py("double", "0x10")
    ('15', '16.0')
    >>> held_default_py("bool", "true")
    'True'
    >>> held_default_py("double", "M_PI") is None
    True
    """
    meta = _CTYPE_META.get(ctype)
    if meta is None or meta["kind"] == "str":
        return None
    if is_c_only_default(ctype, default):
        return None
    if ctype == "bool":
        return bool_default_py(default or "0")
    if meta["kind"] == "complex":
        value: "int | float | complex | None" = (
            _complex_default(default) if default.strip() else 0j
        )
    else:
        value = c_literal_value(default) if default.strip() else 0
    if meta["kind"] == "int":
        return repr(value) if isinstance(value, int) else None
    return None if value is None else repr(_store(ctype, value))


#: gh-2137: the suffixes C accepts, by the constant they end. An integer
#: constant takes ``u`` and one of ``l`` / ``ll`` (the two letters of
#: ``ll`` in one case), in either order; a floating constant one of ``f``
#: and ``l``. :data:`_C_NUMERIC_LITERAL` reads any run of the letters, so
#: ``1f`` and ``1.5u`` -- which C refuses -- read as numbers without this.
_C_INT_SUFFIX = _re.compile(r"(?:[uU](?:ll|LL|[lL])?|(?:ll|LL|[lL])[uU]?)?")
_C_FLOAT_SUFFIX = _re.compile(r"[fFlL]?")


def _constant_error(text: str, limits: "tuple | None" = None) -> str:
    """Why a numeric literal is no C constant, else ``""``.

    gh-2137. Which constant a literal is -- integer or floating -- is its
    spelling's, not the declared type's: ``2U`` is an integer constant C
    converts into a ``double``, and ``1f`` no constant at all. Its suffix
    must be one that constant takes, and an integer constant's magnitude
    must fit the widest type it may have: ``unsigned long long`` for a hex,
    an octal or a ``u``-suffixed one, ``long long`` for a decimal without
    ``u`` -- so ``18446744073709551615`` has no type, and neither has the
    ``9223372036854775808`` that ``-9223372036854775808`` negates (C99
    6.4.4.1; GCC reads both as unsigned, with a warning). *limits*, an
    integer row's ``limits``, names the C constant that says it instead.

    >>> [_constant_error(t) for t in ("7lu", "7LLU", "0x1F", "1E3f", "2.L")]
    ['', '', '', '', '']
    >>> print(_constant_error("1f"))
    `f` is not a suffix of an integer constant (`1` has no point or exponent), which takes `u` and `l` or `ll`.
    >>> print(_constant_error("1.5u"))
    `u` is not a suffix of a floating constant, which takes `f` or `l`.
    >>> [_constant_error(t) for t in ("18446744073709551615U", "0x1p3")]
    ['', '']
    >>> print(_constant_error("-9223372036854775808"))
    `9223372036854775808` is too large for a decimal integer constant without a `u` suffix, which is signed: its largest is 9223372036854775807.
    >>> print(_constant_error("-9223372036854775808", ("INT64_MIN", "X")))
    `9223372036854775808` is too large for a decimal integer constant without a `u` suffix, which is signed: its largest is 9223372036854775807. Write the C constant `INT64_MIN`.
    """
    m = _C_NUMERIC_LITERAL.match(text)
    if m is None:
        return ""
    value, suffix = m.group("value"), m.group("suffix")
    body = value.lstrip("+-")
    integer = body[:2] in ("0x", "0X") or not (set(body) & set(".eE"))
    if integer and not _C_INT_SUFFIX.fullmatch(suffix):
        return (
            f"`{suffix}` is not a suffix of an integer constant (`{value}`"
            " has no point or exponent), which takes `u` and `l` or `ll`."
        )
    if not integer and not _C_FLOAT_SUFFIX.fullmatch(suffix):
        return (
            f"`{suffix}` is not a suffix of a floating constant, which takes"
            " `f` or `l`."
        )
    py = _py_number(body)
    if not integer or py is None:
        return ""
    magnitude = _ast.literal_eval(py)
    decimal = py.isdigit()
    if magnitude > 2**64 - 1:
        why = f"`{body}` is too large for any C integer constant."
    elif decimal and "u" not in suffix.lower() and magnitude > 2**63 - 1:
        why = (
            f"`{body}` is too large for a decimal integer constant without"
            " a `u` suffix, which is signed: its largest is"
            f" {2**63 - 1}."
        )
    else:
        return ""
    if limits is not None:
        why += f" Write the C constant `{limits[value[0] != '-']}`."
    return why


def _int_range(ctype: str) -> "tuple[int, int]":
    """The values integer *ctype* holds, read off its row's numpy type.

    gh-2137. The row's ``py_type`` names the width and the sign
    (``np.uint8``); ``np.intp`` / ``np.uintp`` are pointer-wide, 64 bits on
    every platform jm builds for. ``limits`` names the same range for C.

    >>> _int_range("uint8_t"), _int_range("int")
    ((0, 255), (-2147483648, 2147483647))
    >>> _int_range("size_t")[1] == 2**64 - 1
    True
    """
    m = _re.fullmatch(r"np\.(u?)int(\d+|p)", _CTYPE_META[ctype]["py_type"])
    assert m is not None, ctype
    bits = 64 if m.group(2) == "p" else int(m.group(2))
    if m.group(1):
        return 0, 2**bits - 1
    return -(2 ** (bits - 1)), 2 ** (bits - 1) - 1


def _range_error(
    ctype: str, default: str, value: "int | float | complex"
) -> str:
    """Why *value* (C's reading of *default*) is not a *ctype* value.

    gh-2137. ``""`` when it is: an integer within the type's range, or a
    floating or complex value that stays finite once stored.
    """
    shown = default.strip()
    if isinstance(value, int) and int_limits(ctype) is not None:
        lo, hi = _int_range(ctype)
        if lo <= value <= hi:
            return ""
        # Below an unsigned floor, `-1` meaning every bit set: the ceiling.
        macro = _CTYPE_META[ctype]["limits"][value > hi or lo == 0]
        return (
            f"default `{shown}` is out of range for `{ctype}` [{lo}, {hi}]:"
            " C stores a different value, and the binding refuses it as an"
            f" argument. Write a value in that range, or the C constant"
            f" `{macro}`."
        )
    if isinstance(value, int):
        return ""
    held = _store(ctype, value)
    parts = (
        (value.real, value.imag) if isinstance(value, complex) else (value,)
    )
    stored = (held.real, held.imag) if isinstance(held, complex) else (held,)
    if all(_math.isfinite(x) for x in parts + stored):
        return ""
    return (
        f"default `{shown}` is out of range for `{ctype}`: it exceeds the"
        " largest finite value the type holds. Write a value in range, or a"
        " C constant (`INFINITY`)."
    )


def literal_default_error(ctype: str, default: str) -> str:
    """Why a numeric *default* has no Python spelling for *ctype*, else ``""``.

    gh-1946. A declared default is ONE value with two spellings, C's and
    Python's, and every Python face -- the generated test, the stub's
    signature and its doctest, the runtime docstring -- writes the Python
    one. Two literals jm accepted as numbers had none:

    * an octal with a digit octal lacks, ``08``. C refuses it too;
    * a floating literal for an integer type, ``1.5`` or ``1e3`` into an
      ``int``. C converts it silently, and Python refuses a float for an
      integer parameter, so the generated test cannot construct the object.

    Refused where the default is declared -- a state field, an init-param,
    a method or function parameter, on the command line and in a manifest --
    and by :func:`~._context._types._py_default`, which every Python face
    reads, rather than rendered into Python that fails.

    gh-2137: and one C has no reading of, which jm wrote into the C faces
    verbatim, failing at compile or test time:

    * a ``bool`` spelled ``TRUE`` / ``True`` -- every Python face read it as
      a bool literal, and C has no such name;
    * a suffix C refuses for the constant it ends (``1f``, ``1.5u``);
    * a value outside the declared type's range: ``300`` for a ``uint8_t``,
      ``-1`` for any unsigned type (its every-bits-set value is the
      ``*_MAX`` constant), ``1e39`` for a ``float``.

    A C expression jm cannot evaluate -- ``UINT8_MAX``, ``M_PI``,
    ``(float)x`` -- is not a literal and is not this function's.

    A default that is not a numeric literal at all is not this function's
    business: a C constant is :func:`is_c_only_default`'s, and an init-param
    refuses one through :func:`default_type_error`.

    Returns
    -------
    str
        Empty when the default has a Python spelling, else a sentence
        naming the declared type and the offending value.

    Examples
    --------
    >>> literal_default_error("double", "0.1L"), literal_default_error("int", "017")
    ('', '')
    >>> literal_default_error("int", "LVL_INFO")
    ''
    >>> print(literal_default_error("size_t", "1e3"))
    default `1e3` is not an integer, and `size_t` holds one: C converts it to 1000, and Python refuses a float for an integer parameter. Write it as an integer literal (`1000`).
    >>> print(literal_default_error("uint8_t", "300"))
    default `300` is out of range for `uint8_t` [0, 255]: C stores a different value, and the binding refuses it as an argument. Write a value in that range, or the C constant `UINT8_MAX`.
    >>> print(literal_default_error("bool", "TRUE"))
    default `TRUE` is not a C bool: C spells it in lower case, and jm writes the default into C as declared. Write `true`.
    >>> print(literal_default_error("int", "09"))
    default `09` is not a C number for `int`: a leading 0 makes an integer octal, and 8 and 9 are not octal digits. Write it without the leading zero.
    """
    meta = _CTYPE_META.get(ctype)
    if meta is None or not default.strip():
        return ""
    shown = default.strip()
    if ctype == "bool":
        # gh-2137: a case-variant of a bool literal reads as one on every
        # Python face (`bool_default_py`) while C is written as declared.
        # C has no `TRUE` or `True`: refused, as gh-1946 refused `1e3`
        # rather than respelling it, naming the one spelling C accepts.
        if shown in BOOL_LITERALS or shown.lower() not in BOOL_LITERALS:
            return ""
        return (
            f"default `{shown}` is not a C bool: C spells it in lower case,"
            " and jm writes the default into C as declared. Write"
            f" `{shown.lower()}`."
        )
    kind = meta["kind"]
    octal = (
        f"default `{shown}` is not a C number for `{ctype}`: a leading 0"
        " makes an integer octal, and 8 and 9 are not octal digits. Write"
        " it without the leading zero."
    )
    if kind == "complex":
        m = _C_COMPLEX_LITERAL.match(default)
        if not m:
            return ""
        for part in m.groups():
            why = _constant_error(part or "")
            if why:
                return f"default `{shown}` is not valid C for `{ctype}`: {why}"
        readings = _complex_readings(default)
        if readings is None:
            return octal
        return _range_error(ctype, default, readings[1])
    if kind not in ("int", "float") or not _C_NUMERIC_LITERAL.match(default):
        return ""
    why = _constant_error(default, int_limits(ctype))
    if why:
        return f"default `{shown}` is not valid C for `{ctype}`: {why}"
    value = c_literal_value(default)
    if value is None:
        return octal
    if kind == "int" and not isinstance(value, int):
        whole = _math.isfinite(value) and value == int(value)
        return (
            f"default `{default.strip()}` is not an integer, and `{ctype}`"
            " holds one: C converts it"
            + (f" to {int(value)}" if _math.isfinite(value) else "")
            + ", and Python refuses a float for an integer parameter."
            " Write it as an integer literal"
            + (f" (`{int(value)}`)." if whole else ".")
        )
    return _range_error(ctype, default, value)


#: The one ``const char *`` default that is not text: the null pointer.
_C_NULL = "NULL"


def is_nullable_string(ctype: str, default: str) -> bool:
    """True when a ``const char *`` parameter declares ``NULL`` as a value.

    gh-1271. A string parameter has two different optionalities and jm used to
    offer neither. ``default = "NULL"`` says the C side has a meaning for *no
    string* -- it is the spelling every other default uses, the C literal --
    so the binding must let a caller say so, and ``PyArg`` already spells that
    ``z`` ("str or None") rather than ``s``.

    Read as the pair, never as the type alone: a **required** ``const char *``
    stays ``s`` and rejects ``None``, because nothing declared that NULL means
    anything there. That is why this takes the default as well.

    Examples
    --------
    >>> is_nullable_string("const char *", "NULL")
    True
    >>> is_nullable_string("const char *", '"/dev/null"')
    False
    >>> is_nullable_string("const char *", "")
    False
    >>> is_nullable_string("int", "NULL")
    False
    """
    return ctype == "const char *" and default.strip() == _C_NULL


def param_fmt(ctype: str, default: str = "") -> str:
    """The ``PyArg_ParseTuple`` format char for a parameter of *ctype*.

    ``_CTYPE_META[ctype]["fmt"]`` answers this for the type; the parameter's
    **default** can change it, and that is the whole of what this adds. Every
    face that parses a parameter goes through here so a nullable string cannot
    be nullable on one surface and not on its sibling -- the constructor, the
    method and the module function each assembled the char themselves.

    Examples
    --------
    >>> param_fmt("const char *")
    's'
    >>> param_fmt("const char *", "NULL")
    'z'
    >>> param_fmt("double", "1.0")
    'd'
    """
    if is_nullable_string(ctype, default):
        return "z"
    return _CTYPE_META[ctype]["fmt"]


def wider_than_double(ctype: str) -> "str | None":
    """The C type integer *ctype* parses through, when a double cannot hold it.

    gh-2139. A ``double`` holds every integer of magnitude up to 2**53 and
    not every one past it, so a face that carries an integer as a double --
    cJSON's only number is one -- changes a wider type's value with no
    error. Which types are wider is the type table's own statement, not a
    list of names: every integer row names the C type its binding parses
    through (``parse_type``), and that is a ``long long`` exactly when the
    type needs more than 32 bits -- an ``int64_t``, a ``size_t`` or a
    ``ptrdiff_t`` -- except a row that carries ``bounds``, which holds fewer
    values than it parses through (a ``uint32_t`` parses through a
    ``long long`` so its whole range survives the parse, gh-2144; an
    ``int32_t`` does too, so no binding parses through the platform-wide
    ``long``, gh-2269). No row
    needs between 33 and 53 bits, which
    ``tests/test_gh2139_composer_json_64bit.py`` holds against numpy's own
    width for every row.

    Parameters
    ----------
    ctype : str
        A C type spelling; one with no ``_CTYPE_META`` row is not wider.

    Returns
    -------
    str or None
        ``"unsigned long long"`` or ``"long long"`` -- the C type that holds
        every value of *ctype*, whose signedness is *ctype*'s -- or ``None``
        for a type a double holds exactly (a narrower integer, a floating
        type) or that is not a number.

    Examples
    --------
    >>> wider_than_double("uint64_t")
    'unsigned long long'
    >>> wider_than_double("ptrdiff_t")
    'long long'
    >>> wider_than_double("uint32_t") is None
    True
    >>> wider_than_double("double") is None
    True
    """
    meta = _CTYPE_META.get(ctype, {})
    parse_type = meta.get("parse_type", "")
    # A row with `bounds` holds fewer values than it parses through (gh-2144):
    # a `uint32_t` parses through a `long long` so the whole range survives
    # the parse, and is still 32 bits wide.
    if (
        meta.get("kind") == "int"
        and parse_type.endswith("long long")
        and "bounds" not in meta
    ):
        return parse_type
    return None


def int_limits(ctype: str) -> "tuple[str, str] | None":
    """The C expressions naming integer *ctype*'s range, read off its row.

    gh-2247. Every integer row carries ``limits`` (gh-2225): `_fwint`
    derives it from a fixed-width spelling, and ``int`` declares
    ``INT_MIN`` / ``INT_MAX``. This reads it, so the JSON reader, the
    command line and the binding refuse one range. The compiler states the
    range, not jm. ``bool`` is not a range -- converting any number to it
    is defined -- and a non-integer row has none.

    Parameters
    ----------
    ctype : str
        A C type spelling; one with no ``_CTYPE_META`` row has no range.

    Returns
    -------
    tuple of str or None
        ``(floor, ceiling)``: ``<limits.h>`` / ``<stdint.h>`` macros, an
        unsigned type's floor the literal ``0``; or ``None``.

    Examples
    --------
    >>> int_limits("int8_t")
    ('INT8_MIN', 'INT8_MAX')
    >>> int_limits("uint32_t")
    ('0', 'UINT32_MAX')
    >>> int_limits("int")
    ('INT_MIN', 'INT_MAX')
    >>> int_limits("bool") is None, int_limits("double") is None
    (True, True)
    """
    meta = _CTYPE_META.get(ctype, {})
    if meta.get("kind") != "int" or ctype == "bool":
        return None
    return meta["limits"]


def string_default_literal(default: str) -> str:
    """A ``const char *`` default's Python spelling.

    ``NULL`` is the null pointer and becomes ``None``; anything else is text
    and must already be quoted in the manifest, which is the convention every
    non-NULL string default has always used.

    It used to become ``""`` on the init-param face, and the comment there
    said why: *"None would fit the semantics better, but the generated CPython
    binding uses the `s` format code which rejects None."* :func:`param_fmt`
    removes that constraint, so the workaround goes with it -- ``""`` was a
    different value from the one declared, and the generated doctest
    constructed with it.

    Shared rather than written twice, on gh-1043's precedent: the two
    ``_py_default`` peers each own their own branch structure, and this is the
    one answer inside them that had drifted.

    Examples
    --------
    >>> string_default_literal("NULL")
    'None'
    >>> string_default_literal('"/dev/null"')
    '"/dev/null"'
    >>> string_default_literal("")
    '...'
    """
    if default.strip() == _C_NULL:
        return "None"
    return default if default.strip() else "..."


def py_param_annotation(
    base: str, ctype: str, default: str, *, writable: bool = False
) -> str:
    """The ``.pyi`` annotation of one parameter of *ctype*.

    An ARRAY parameter is annotated by :func:`array_param_annotation`, its one
    spelling on every face (gh-1724), and *base* is not read: a caller holding
    a parameter of either kind asks here and cannot spell an array itself.
    *writable* is :func:`param_writable` of it, passed through.

    Any other parameter is *base*, widened to ``| None`` when the parameter
    accepts ``None``. The annotation and the format char are one decision read
    in two places, so they are derived from the same predicate. A stub saying
    ``str`` for a parameter the binding accepts ``None`` on is the mismatch
    gh-805 §E is the worked example of -- the module-aggregated stub offering a
    call the binding refused.

    Examples
    --------
    >>> py_param_annotation("str", "const char *", "NULL")
    'str | None'
    >>> py_param_annotation("str", "const char *", '"x"')
    'str'
    >>> py_param_annotation("ignored", "float[]", "")
    'npt.NDArray[np.float32]'
    """
    if ctype.endswith("[]"):
        return array_param_annotation(ctype, writable=writable)
    if is_nullable_string(ctype, default):
        return f"{base} | None"
    return base


def takes_byte_buffer(ctype: str) -> bool:
    """Whether a parameter of *ctype* reads a byte buffer as its elements.

    True for a 1-D array of a one-byte integer, ``uint8_t[]`` / ``int8_t[]``
    -- the element types for which the binding's ``jm_array_arg`` takes one
    element per byte (gh-1700). Keyed on the numpy dtype, as the C helper is keyed on
    the typenum, so a new one-byte spelling cannot be missed by one side.

    The stub says so too, for an input: :func:`array_param_annotation` widens
    such a parameter by :data:`BYTE_BUFFER_PY_TYPES`.

    >>> takes_byte_buffer("uint8_t[]"), takes_byte_buffer("int8_t[]")
    (True, True)
    >>> takes_byte_buffer("uint8_t[][]"), takes_byte_buffer("bool[]")
    (False, False)
    """
    if not ctype.endswith("[]") or ctype.endswith("[][]"):
        return False
    meta = _CTYPE_META.get(ctype[:-2])
    return bool(meta) and meta.get("py_type") in ("np.uint8", "np.int8")


#: The builtin byte buffers a one-byte integer array INPUT accepts (gh-1700).
#: ``collections.abc.Buffer`` would say it exactly but is 3.12+, and a stub
#: must parse on every Python jm supports.
BYTE_BUFFER_PY_TYPES = "bytes | bytearray | memoryview"


#: What a ``.pyi`` writes after the annotation of an array the caller may
#: leave out -- an init-param's, method's or function's ``default = "[]"``,
#: or ``optional`` dispatch. Omitting it and passing ``None`` reach C the
#: same way, so the signature admits ``None`` (gh-2945): ``= ...`` alone
#: refused, to a type checker, a call the binding accepts.
OMITTABLE_ARRAY_SUFFIX = " | None = None"


def array_param_annotation(
    ctype: str, *, writable: bool = False, also: str = ""
) -> str:
    """The ``.pyi`` annotation of an array PARAMETER of element type *ctype*.

    gh-1724. The ONE spelling of an array argument, on every face that takes
    one -- a constructor argument however it is declared (required, defaulted
    ``"[]"``, ``--array-arg``, optional dispatch), a method or module-function
    parameter, a named method's array ``x``, the ``steps()`` input and its
    ``out=``, an array property's setter, and a handle or capsule method's
    array -- and for both stub generators, the standalone ``_context`` one and
    the module-aggregated ``_stubs``. Each face spelled its own before this,
    and they disagreed: the standalone constructor said ``npt.ArrayLike``
    (which admits a ``str``) where the module peer said ``NDArray[...]``, and
    only some faces widened a byte array to ``bytes | bytearray |
    memoryview`` (gh-1819).

    The annotation states EXACTLY what the jm user declared: ``npt.NDArray``
    of the element's dtype. This is deliberately narrower than the runtime,
    which converts whatever numpy accepts -- a list, a tuple, an ndarray of a
    safely castable dtype -- so a type checker asks for the declared ndarray.

    One widening is jm's own declared behaviour rather than numpy's: a 1-D
    one-byte integer INPUT reads a byte buffer directly, one element per byte
    (gh-1700, :func:`takes_byte_buffer`), so it also admits
    :data:`BYTE_BUFFER_PY_TYPES`. A *writable* parameter (``out`` /
    ``mutable``, :func:`param_writable`) does not: it is the caller's own
    buffer for C to fill, and its binding takes only a writable ndarray of the
    exact dtype (gh-1733).

    *ctype* may be the array type (``float[]``, ``double[][]``) or its element
    (``float``, as a ``steps()`` input's ``arg_type`` is): a stub annotation
    does not carry the rank. *also* is a dtype-dispatch parameter's second
    element type (``real_type``): the binding takes an array of either and
    calls a different constructor for each, so the stub names both. An element
    jm has no dtype for -- a ``record_dtype`` struct, which jm never sees the
    definition of, so its dtype exists only at runtime -- is ``Any``.

    >>> array_param_annotation("float[]")
    'npt.NDArray[np.float32]'
    >>> array_param_annotation("uint8_t[]")
    'npt.NDArray[np.uint8] | bytes | bytearray | memoryview'
    >>> array_param_annotation("uint8_t[]", writable=True)
    'npt.NDArray[np.uint8]'
    >>> array_param_annotation("uint8_t")
    'npt.NDArray[np.uint8] | bytes | bytearray | memoryview'
    >>> array_param_annotation("double[][]")
    'npt.NDArray[np.float64]'
    >>> array_param_annotation("float _Complex")
    'npt.NDArray[np.complex64]'
    >>> array_param_annotation("float _Complex[]", also="float[]")
    'npt.NDArray[np.complex64] | npt.NDArray[np.float32]'
    >>> array_param_annotation("my_rec_t")
    'npt.NDArray[Any]'
    """
    elems = [array_elem_ctype(ctype)] + (
        [array_elem_ctype(also)] if also else []
    )
    ann = " | ".join(
        f"npt.NDArray[{_CTYPE_META.get(e, {}).get('py_type', 'Any')}]"
        for e in elems
    )
    # An element type is a 1-D array of itself (a `steps()` input).
    one_d = ctype if ctype.endswith("[]") else f"{ctype}[]"
    if not writable and takes_byte_buffer(one_d):
        ann = f"{ann} | {BYTE_BUFFER_PY_TYPES}"
    return ann


def default_type_error(ctype: str, default: str) -> str:
    """``""`` when *default* is a valid literal for *ctype*, else why not.

    gh-1099. A manifest may carry any string as an init-param ``default``, and
    nothing checked it against the type declared beside it. The value is
    emitted **verbatim** into three Python-facing places and one C one, so a
    default of the wrong type does not fail where it was written:

    * the C local — ``int mode = hann;``, which does not compile;
    * both ``_py_default`` peers, which seed a ``.pyi`` signature. The integer
      branch emitted a bare undefined name; the FLOAT branch appended ``.0`` to
      it, giving ``x: float = hann.0`` — a **SyntaxError** that breaks the
      entire stub. That is gh-515's failure mode in the one branch gh-515 did
      not cover;
    * ``_app``, which seeds an ``argparse`` default and so raises ``NameError``
      when the generated app starts.

    None of those names the manifest, and the earliest of them is a compiler
    error one command later. Checking here says it where it was written.

    **A constant is a real use case, and it has its own spelling.** ``INT_MAX``
    is a macro and ``hann`` is a typo; only the compiler can tell them apart,
    and jm can render neither as the Python literal the stub, the docstring
    example and the app flag all need. ``default_raw`` is the key that says
    "this is C, not a literal" — it puts the text straight into the C and
    leaves the Python faces with ``...``, which is exactly right for a value
    jm cannot evaluate. So the constant keeps working and only the typo is
    refused.

    ``const char *`` accepts anything: its value *is* text, and ``NULL`` is
    already given a meaning by :func:`~._context._types._py_default`.

    Returns
    -------
    str
        Empty when the default is usable, else a sentence naming the declared
        type and the offending value, ready to drop into a refusal.

    Examples
    --------
    >>> default_type_error("int", "16")
    ''
    >>> default_type_error("size_t", "0U")
    ''
    >>> default_type_error("double", "1.5f")
    ''
    >>> default_type_error("bool", "true")
    ''
    >>> default_type_error("const char *", "/dev/null")
    ''
    >>> default_type_error("int", "")
    ''
    >>> print(default_type_error("int", "hann"))
    default `hann` is not a valid `int` literal. jm renders a default into C, into the .pyi and into the generated app's flags, and a C identifier can be none of those three.
      If `hann` is a C constant, declare it as `default_raw = "hann"` — that emits it into the C unchanged and leaves the Python side with no default, which is what jm can honestly say about a value it cannot evaluate.
      Otherwise spell the value.
    >>> default_type_error("bool", "yes")
    'default `yes` is not a bool. Write `true` or `false`.'

    gh-1946: a numeric literal must also have a Python spelling for the type
    (:func:`literal_default_error`).

    >>> default_type_error("int", "1.5").split(":")[0]
    'default `1.5` is not an integer, and `int` holds one'

    gh-2743: a string enum's default is one of its choices. Any other value
    built a constructor that refused every call omitting the argument, and
    left the generated tests no choice to seed the C test with (gh-2565).

    >>> default_type_error("string_enum:lo,hi", "hi")
    ''
    >>> print(default_type_error("string_enum:lo,hi", "mid"))
    default `mid` is not one of the choices "lo", "hi". Name one of them, or drop the default to make the parameter required.
    """
    if not default.strip():
        return ""
    if is_string_enum_type(ctype):
        choices = string_enum_choices(ctype)
        if default in choices:
            return ""
        named = ", ".join(f'"{c}"' for c in choices)
        return (
            f"default `{default}` is not one of the choices {named}. Name"
            " one of them, or drop the default to make the parameter"
            " required."
        )
    meta = _CTYPE_META.get(ctype)
    if meta is None:
        return ""
    kind = meta["kind"]
    if kind == "str":
        return ""
    why = literal_default_error(ctype, default)
    if why:
        return why
    if kind == "complex":
        # gh-1561: one parser, shared with every Python face.
        if complex_default_py(default) is not None:
            return ""
        return (
            f"default `{default}` is not a valid `{ctype}` literal. Write it"
            " as `re`, `im * I` or `re + im * I` (for example"
            " `1.0 + 0.5 * I`).\n"
            f"  If `{default}` is a C constant, declare it as `default_raw ="
            f' "{default}"` -- that emits it into the C unchanged and leaves'
            " the Python side with no default."
        )
    if ctype == "bool":
        # `bool`'s kind is "int", so this must dispatch on the concrete ctype
        # — the same reason gh-610 gave for the branch in `_py_default`.
        if default.strip().lower() in BOOL_LITERALS:
            return ""
        return f"default `{default}` is not a bool. Write `true` or `false`."
    if _C_NUMERIC_LITERAL.match(default):
        return ""
    return (
        # "a valid `<ctype>` literal" rather than "an int"/"a double": the
        # article would have to vary with the type name, and a helper for that
        # is a lot of machinery for one message.
        f"default `{default}` is not a valid `{ctype}` literal. jm renders a"
        " default into C, into the .pyi and into the generated app's flags,"
        " and a C identifier can be none of those three.\n"
        f"  If `{default}` is a C constant, declare it as `default_raw ="
        f' "{default}"` — that emits it into the C unchanged and leaves the'
        " Python side with no default, which is what jm can honestly say"
        " about a value it cannot evaluate.\n"
        "  Otherwise spell the value."
    )


#: The spellings of a ``bool`` default Python can restate, lower-cased.
#: One set for the init-param refusal (:func:`default_type_error`), the
#: C-only predicate and both ``_py_default`` peers (gh-1506).
BOOL_LITERALS = ("true", "false", "0", "1")


def bool_default_py(default: str) -> str:
    """``True`` / ``False`` for a bool literal in :data:`BOOL_LITERALS`.

    >>> bool_default_py("TRUE"), bool_default_py("1"), bool_default_py("0")
    ('True', 'True', 'False')
    """
    return "True" if default.strip().lower() in ("true", "1") else "False"


def is_c_only_default(ctype: str, default: str) -> bool:
    """True when a numeric *default* is C that Python cannot spell.

    gh-1488. A **state** default is not refused the way an init-param's is
    (:func:`default_type_error`): ``--state threshold:int:LVL_INFO`` is the
    ordinary way to seed a field from a header constant, and the C faces --
    the reset body, the binding's local, the C test -- all compile against it.
    Only the Python faces cannot say it, so each asks this one question and
    answers without the value: the signature says ``...``, a construction
    call omits the keyword (the binding's own default applies), and a test
    reads the value back from the object instead of restating it.

    The predicate is the numeric-literal pattern :func:`default_type_error`
    already accepts, so "a literal" means one thing in both places; for
    ``bool`` it is :data:`BOOL_LITERALS`; for the complex kinds it is
    :func:`complex_default_py` (gh-1561). ``const char *`` is never C-only:
    each ``_py_default`` peer spells it without reading it as a number.

    Examples
    --------
    >>> is_c_only_default("int", "LVL_INFO")
    True
    >>> is_c_only_default("double", "M_PI")
    True
    >>> is_c_only_default("uint64_t", "0U"), is_c_only_default("float", "1.5f")
    (False, False)
    >>> is_c_only_default("int", ""), is_c_only_default("bool", "true")
    (False, False)
    >>> is_c_only_default("const char *", "NULL")
    False
    >>> is_c_only_default("double _Complex", "CPLX_ONE")
    True
    >>> is_c_only_default("double _Complex", "1.0 + 2.0 * I")
    False

    gh-1506: a ``bool`` default is C-only when it is not one of the
    :data:`BOOL_LITERALS` -- ``FLAG_ON`` was read as ``False`` on every
    Python face while C wrote the constant.

    >>> is_c_only_default("bool", "FLAG_ON"), is_c_only_default("bool", "1")
    (True, False)
    """
    if not default.strip():
        return False
    if ctype == "bool":
        return default.strip().lower() not in BOOL_LITERALS
    meta = _CTYPE_META.get(ctype)
    if meta is not None and meta["kind"] == "complex":
        return complex_default_py(default) is None
    if meta is None or meta["kind"] not in ("int", "float"):
        return False
    return not _C_NUMERIC_LITERAL.match(default)


def c_param_names(params) -> list[str]:
    """The identifiers :func:`c_param_parts` declares, in the same order.

    Its companion, because four sites needed the declarations *and* the names
    -- a generated stub body suppresses each one with ``(void)n;`` -- and
    re-deriving the names beside a second copy of the expansion is how the
    expansion came to exist four times (gh-1272).

    Examples
    --------
    >>> c_param_names([("rx", "float _Complex[]"), ("t0", "size_t")])
    ['rx', 'rx_len', 't0']
    >>> c_param_names([("blob", "bytes")])
    ['blob', 'blob_len']
    """
    return [
        part.rsplit(None, 1)[-1].lstrip("*") for part in c_param_parts(params)
    ]


def param_writable(p) -> bool:
    """True when a declared ARRAY param is the caller's buffer to write into.

    A manifest param says so with ``out = true``, or with its synonym
    ``mutable = true`` (gh-170). The two keys mean one thing, so every face
    asks this one question: the prototype drops the ``const``, and the
    binding refuses any array it cannot hand over as the caller's own memory
    (exact dtype, C-contiguous, writable -- `_coerce.out_buffer_guard`),
    because anything else makes numpy substitute a temporary that the C
    function fills and the binding then discards (gh-1491).

    Only a ``dict`` param can carry either key. A tuple is the CLI's
    ``(name, type[, default])`` and has no slot for it, so it is never
    writable here -- a tuple's third element is a DEFAULT, and reading it as
    a flag would make every defaulted param writable.

    Examples
    --------
    >>> param_writable({"name": "y", "type": "float[]", "out": True})
    True
    >>> param_writable({"name": "y", "type": "float[]", "mutable": True})
    True
    >>> param_writable({"name": "x", "type": "float[]"})
    False
    >>> param_writable(("y", "float[]", "0"))
    False
    """
    return isinstance(p, dict) and bool(
        truthy(p.get("out")) or truthy(p.get("mutable"))
    )


def zero_return(return_type: str) -> str:
    """The ``return`` of *return_type*'s zero, or "" for ``void``.

    The neutral value a fixed-output stub returns, and what
    `_method.impl_default_return` completes a body with: one spelling, so the
    two cannot differ. A registered scalar returns its ``_CTYPE_META``
    zero. Any other type is a record returned by value -- ``single``, or a
    declared record element as a fixed return (gh-1405) -- and returns a
    zeroed C99 compound literal. The fixed stub emitted no ``return`` at
    all for that kind, so a fresh scaffold fell off the end of a non-void
    function (gh-2248). A module function returning one record by value
    (gh-2755) completes its stub with the same line.

    >>> zero_return("float")
    'return (float)0.0f;'
    >>> zero_return("iq16_t")
    'return (iq16_t){0};'
    >>> zero_return("void")
    ''
    """
    if return_type == "void":
        return ""
    meta = _CTYPE_META.get(return_type)
    return f"return ({return_type}){meta['zero'] if meta else '{0}'};"


def param_scalar_out(p) -> bool:
    """True when a declared SCALAR param is an output the C function writes.

    gh-2683. ``out = true`` (or its synonym ``mutable``, the one question
    :func:`param_writable` asks) on an array names the caller's buffer; on a
    scalar it names a value the C function hands BACK: its prototype takes
    ``T *name``, the binding passes the address of a zeroed local, and
    Python never passes it -- the value comes back as the result. A module
    function supports it; a method refuses it at load
    (`_config.scalar_out_errors`).

    A tuple is the CLI's positional form, whose third slot is the C writers'
    ``is_out`` flag; only a ``dict`` is a manifest row, so only a row is
    asked here, exactly as :func:`param_writable` reads it.

    Examples
    --------
    >>> param_scalar_out({"name": "n", "type": "int", "out": True})
    True
    >>> param_scalar_out({"name": "y", "type": "float[]", "out": True})
    False
    >>> param_scalar_out({"name": "n", "type": "int"})
    False
    """
    return param_writable(p) and not is_array_param_type(str(p.get("type")))


def fn_input_params(params) -> list:
    """The params a module function's CALLER passes, in declared order.

    Every param but a scalar out (:func:`param_scalar_out`, gh-2683), which
    the binding declares itself and returns. The binding's parse, the
    ``.pyi`` signature and the generated contract test all read this, so a
    face cannot ask for an argument another face does not take.

    >>> [p["name"] for p in fn_input_params([
    ...     {"name": "mbps", "type": "int"},
    ...     {"name": "code", "type": "int", "out": True}])]
    ['mbps']
    """
    return [p for p in params if not param_scalar_out(p)]


def c_param_parts(params) -> list[str]:
    """Expand a method/function param list into C parameter declarations.

    The one place that knows how a declared param becomes C. An array param
    expands to **two** C parameters — an element pointer and a `size_t`
    length — and every generated prototype, stub signature and binding call
    has to agree on that expansion or the project will not link. The pointer
    is ``const`` unless the param is the caller's buffer to write
    (:func:`param_writable`, gh-1491).

    Accepts either shape jm carries params in: ``(name, type)`` tuples (the
    CLI form) or ``{"name": ..., "type": ...}`` dicts (the manifest / apply
    replay form, which also carries `default`, `capsule`, `out`).

    Parameters
    ----------
    params : list of tuple or list of dict
        Declared params, in order.

    Returns
    -------
    list of str
        C parameter declarations, e.g.
        ``["const float _Complex *rx", "size_t rx_len", "size_t t0"]``.

    Examples
    --------
    >>> c_param_parts([("rx", "float _Complex[]"), ("t0", "size_t")])
    ['const float _Complex *rx', 'size_t rx_len', 'size_t t0']
    >>> c_param_parts([{"name": "n", "type": "int", "default": "4"}])
    ['int n']
    >>> c_param_parts([{"name": "y", "type": "float[]", "out": True}])
    ['float *y', 'size_t y_len']

    A pseudo-type is not a C type, and this is where it stops being one
    (gh-1272). ``bytes`` expands to two C parameters exactly as an array
    does -- the borrowed buffer and its length:

    >>> c_param_parts([("meta", "path")])
    ['const char * meta']
    >>> c_param_parts([("blob", "bytes")])
    ['const void * blob', 'size_t blob_len']
    """
    parts: list[str] = []
    for p in params:
        pname, ptype = (p["name"], p["type"]) if isinstance(p, dict) else p[:2]
        if is_array_param_type(ptype):
            elem_disp = array_elem_ctype(ptype)
            qual = "" if param_writable(p) else "const "
            parts.append(f"{qual}{elem_disp} *{pname}")
            parts.append(f"size_t {pname}_len")
        elif ptype == "path":
            # `path` names a Python-side coercion, not a C type. The
            # prototype takes what `PyBytes_AS_STRING` hands it. Without this
            # the sacred `_core.h` declared `int f(state_t *, path meta)`,
            # which does not compile -- and the header is the half the
            # author's `_core.c` is written against.
            from . import _coerce as _c

            parts.append(f"{_c.PATH_C_TYPE} {pname}")
        elif ptype == "bytes":
            from . import _coerce as _c

            parts.append(f"{_c.BYTES_C_TYPE} {pname}")
            parts.append(f"size_t {pname}_len")
        else:
            parts.append(f"{ptype} {pname}")
    return parts


def c_param_list(parts: list[str]) -> str:
    """Join C parameter declarations into a parameter LIST.

    One rule, in one place: a C parameter list reads ``void`` **iff it is
    empty**. `void` there means "takes nothing", so the standard forbids it
    being followed by anything — ``f(void, double *out)`` is not C, and gcc
    says so with *'void' must be the only parameter and unnamed*.

    That is the whole of gh-1072. The rule itself was never in doubt; what
    went wrong is that it was applied to the DECLARED parameters and the
    generated ones were appended afterwards. `fn_c_decl` joined an empty
    param list to ``"void"``, then appended the result-buffer pair a
    ``result_fields`` function needs, and emitted
    ``size_t peaks(void, row_t *result, size_t max_results);`` — accepted by
    jm, exited 0, rejected by the compiler.

    So the fix is not a check but an ORDER: every builder assembles its
    complete list of parts and calls this last. Passing a list rather than a
    joined string is what enforces it — there is nothing to append to
    afterwards.

    Parameters
    ----------
    parts : list of str
        Every C parameter declaration the function takes, in order —
        declared and generated alike.

    Returns
    -------
    str
        The text between the parentheses.

    Examples
    --------
    >>> c_param_list(["double x", "size_t n"])
    'double x, size_t n'
    >>> c_param_list([])
    'void'
    """
    return ", ".join(parts) if parts else "void"


def c_param_suppress(params) -> list[str]:
    """``(void)name;`` statements matching :func:`c_param_parts`' expansion.

    A generated stub must silence every parameter it does not yet use,
    including the synthesised ``<name>_len`` of an array param — otherwise the
    scaffold warns (or fails under ``-Werror``) the moment it is compiled.

    Parameters
    ----------
    params : list of tuple or list of dict
        Declared params, in order — the same input as ``c_param_parts``.

    Returns
    -------
    list of str
        One ``(void)x;`` per generated C parameter.

    Examples
    --------
    >>> c_param_suppress([("rx", "float[]"), ("t0", "size_t")])
    ['(void)rx;', '(void)rx_len;', '(void)t0;']

    A `bytes` param expands to a pointer/length pair like an array does, and
    this re-implemented the expansion rather than reading it -- so it knew
    about `[]` and not about the pseudo-types, and under-suppressed
    `blob_len`:

    >>> c_param_suppress([("blob", "bytes")])
    ['(void)blob;', '(void)blob_len;']
    """
    return [f"(void){n};" for n in c_param_names(params)]


def is_supported_return_type(
    return_type: str, *, allow_array: bool = False
) -> bool:
    """True when ``return_type`` is ``void`` or a registered scalar.

    The single predicate behind every "is this return type real?" check —
    the two CLI front-ends (``jm function --return-type`` /
    ``jm method --return-type``) and the manifest validation that ``jm apply``
    runs. Keeping one copy matters: before gh-595 the CLI rejected an
    unregistered type while the TOML path silently generated a binding that
    discarded the C return value and handed back ``None``.

    A record shape (``result_fields``) legitimately names a user-defined
    struct here, so callers pass that exemption themselves rather than this
    predicate trying to guess the shape.

    Parameters
    ----------
    return_type : str
        The manifest/CLI return type string, e.g. ``"int64_t"``.
    allow_array : bool, optional
        Also accept an array spelling (``"T[]"``) whose element type is
        registered. The two front-ends differ here and always have: the
        ``--return-type`` flags are scalar-or-void only ("must be void or a
        scalar"), while a manifest may declare an array return on a block or
        capsule method, so the manifest walk opts in. Default False, matching
        the CLI.

    Returns
    -------
    bool
        True if a binding can convert this type back to Python.

    Examples
    --------
    >>> is_supported_return_type("void")
    True
    >>> is_supported_return_type("size_t")
    True
    >>> is_supported_return_type("long")
    False
    >>> is_supported_return_type("float _Complex[]")
    False
    >>> is_supported_return_type("float _Complex[]", allow_array=True)
    True
    >>> is_supported_return_type("long[]", allow_array=True)
    False
    """
    if return_type == "void" or return_type in _CTYPE_META:
        return True
    if allow_array and return_type.endswith("[]"):
        return return_type[:-2] in _CTYPE_META
    return False


def unsupported_return_type_help(
    return_type: str, *, allow_void: bool = True
) -> str:
    """Two-line explanation for an unsupported type.

    Renders the supported set, plus a "did you mean" line when the offending
    spelling is a known C synonym of a registered type (see
    ``_RETURN_TYPE_HINTS``).

    Parameters
    ----------
    return_type : str
        The rejected type string, used to look up a suggestion.
    allow_void : bool, optional
        Whether ``void`` belongs in the supported list. True for a return type;
        False for a ``result_fields`` entry (gh-598), where every field is a
        value the binding must convert, so ``void`` is not a candidate and
        listing it would send the reader down a dead end.

    Returns
    -------
    str
        Message body (no trailing newline), ready to append to an
        ``error: ...`` first line.

    Examples
    --------
    >>> print(unsupported_return_type_help("long"))
    Supported: void, bool, const char *, double, double _Complex, float, float _Complex, int, int16_t, int32_t, int64_t, int8_t, long double _Complex, ptrdiff_t, size_t, uint16_t, uint32_t, uint64_t, uint8_t
    Did you mean 'int64_t'? ('long' has a platform-dependent width.)
    >>> print(unsupported_return_type_help("nope", allow_void=False))
    Supported: bool, const char *, double, double _Complex, float, float _Complex, int, int16_t, int32_t, int64_t, int8_t, long double _Complex, ptrdiff_t, size_t, uint16_t, uint32_t, uint64_t, uint8_t
    """
    _prefix = "void, " if allow_void else ""
    msg = f"Supported: {_prefix}{', '.join(sorted(_CTYPE_META))}"
    _rt = return_type.strip()
    hinted = _RETURN_TYPE_HINTS.get(_rt)
    # gh-1180: the array form of every hinted scalar is as easy to type as the
    # scalar, and was silently unhinted — `long[]` got the supported list and
    # no suggestion while `long` got one. Derived rather than enumerated, so a
    # hint added above reaches both spellings; an explicit `<t>[]` entry (like
    # `char[]`'s, which wants a different answer from `char`'s) still wins.
    if hinted is None and _rt.endswith("[]"):
        _base = _RETURN_TYPE_HINTS.get(_rt[:-2])
        if _base is not None:
            hinted = (f"{_base[0]}[]", _base[1])
    if hinted:
        suggestion, why = hinted
        msg += f"\nDid you mean '{suggestion}'? ('{return_type}' {why}.)"
    return msg


# Maps py_type -> NumPy C-API enum constant (for ext.c array ops).
_NP_ENUM: dict[str, str] = {
    "np.float32": "NPY_FLOAT",
    "np.float64": "NPY_DOUBLE",
    "np.complex64": "NPY_COMPLEX64",
    "np.complex128": "NPY_COMPLEX128",
    "np.clongdouble": "NPY_CLONGDOUBLE",
    "np.int8": "NPY_INT8",
    "np.int16": "NPY_INT16",
    "np.int32": "NPY_INT32",
    "np.int64": "NPY_INT64",
    "np.uint8": "NPY_UINT8",
    "np.uint16": "NPY_UINT16",
    "np.uint32": "NPY_UINT32",
    "np.uint64": "NPY_UINT64",
    "np.uintp": "NPY_UINTP",
    "np.intp": "NPY_INTP",
    # bool is a registered scalar arg/return type; without this entry
    # make_sample_ctx's `_NP_ENUM[out_np_dtype]` lookup KeyErrors on it.
    "np.bool_": "NPY_BOOL",
    # const char * has no numeric dtype, which is why an object's step()
    # refuses it (gh-1884, `step_type_error`); the method and record emitters
    # still index this table by every registered type's py_type.
    "str": "NPY_OBJECT",
}

# Maps user-facing numpy dtype names to (C element type, NPY enum constant).
_ARRAY_DTYPE: dict[str, tuple[str, str]] = {
    "float32": ("float", "NPY_FLOAT"),
    "float64": ("double", "NPY_DOUBLE"),
    "complex64": ("float _Complex", "NPY_COMPLEX64"),
    "complex128": ("double _Complex", "NPY_COMPLEX128"),
    "int8": ("int8_t", "NPY_INT8"),
    "int16": ("int16_t", "NPY_INT16"),
    "int32": ("int32_t", "NPY_INT32"),
    "int64": ("int64_t", "NPY_INT64"),
    "uint8": ("uint8_t", "NPY_UINT8"),
    "uint16": ("uint16_t", "NPY_UINT16"),
    "uint32": ("uint32_t", "NPY_UINT32"),
    "uint64": ("uint64_t", "NPY_UINT64"),
    "uintp": ("size_t", "NPY_UINTP"),
    "intp": ("ptrdiff_t", "NPY_INTP"),
}

SUPPORTED_ARRAY_DTYPES: frozenset[str] = frozenset(_ARRAY_DTYPE)

# Reverse of _ARRAY_DTYPE: C element type (with _Complex) -> NPY enum.
_CTYPE_TO_NPY: dict[str, str] = {
    c_type: npy_enum for c_type, npy_enum in _ARRAY_DTYPE.values()
}

SUPPORTED_ARRAY_CTYPES: frozenset[str] = frozenset(_CTYPE_TO_NPY)


def is_out_type(ctype: str) -> bool:
    """True when *ctype* may be a method's or function's ``out_type``.

    ``out_type`` names the element of a fresh ndarray the binding allocates
    per call, so it needs a numpy dtype enum: exactly
    :data:`SUPPORTED_ARRAY_CTYPES`. ``bool``, ``int``, ``const char *`` and
    ``long double _Complex`` are registered scalars that table does not
    carry (a step ``T[]`` of any but the string is legal all the same:
    :data:`STEP_TYPES`), and ``void`` is no element at all.

    gh-1977: ONE predicate for ``--out-type`` on ``jm method`` and
    ``jm function`` and for the manifest's ``out_type``, which
    ``_config.manifest_type_errors`` checks before ``apply`` writes
    anything. The command lines each held an inline membership test and the
    manifest held none, so a row they refuse reached the binding's
    ``_CTYPE_TO_NPY[out_type]`` and ``status`` / ``apply`` died with a bare
    ``KeyError``.

    A module function's ``out_type`` may also carry a length suffix
    (``"float64[M]"``) or be ``"str"``; those are spellings of the
    function's own grammar, read by :func:`parse_out_type`, and the element
    they resolve to is what this predicate is asked about.

    Parameters
    ----------
    ctype : str
        The element C type, as the manifest or command line spells it.

    Returns
    -------
    bool
        True if the binding can allocate an ndarray of this element.

    Examples
    --------
    >>> is_out_type("float"), is_out_type("uint8_t")
    (True, True)
    >>> is_out_type("void"), is_out_type("bool"), is_out_type("float[]")
    (False, False, False)
    """
    return ctype in SUPPORTED_ARRAY_CTYPES


def is_multi_output_type(ctype: str) -> bool:
    """True when *ctype* may be one entry of a method's ``multi_output``.

    Each entry is an extra ``<T> *outN`` scalar the C kernel fills and the
    binding packs into the returned tuple, which needs the type's zero
    literal and its Python conversion: a registered scalar
    (:data:`SUPPORTED_TYPES`), never ``void`` or an array.

    gh-1977: ONE predicate for ``--multi-output`` on ``jm method`` and
    ``jm object`` and for the manifest's ``multi_output``, which
    ``_config.manifest_type_errors`` checks before ``apply`` writes
    anything. Unchecked there, an entry the command lines refuse reached the
    binding's ``_CTYPE_META[rt]["zero"]`` as a bare ``KeyError``.

    Parameters
    ----------
    ctype : str
        One ``multi_output`` entry.

    Returns
    -------
    bool
        True if the binding can declare, fill and return this value.

    Examples
    --------
    >>> is_multi_output_type("uint8_t"), is_multi_output_type("bool")
    (True, True)
    >>> is_multi_output_type("void"), is_multi_output_type("float[]")
    (False, False)
    """
    return ctype in SUPPORTED_TYPES


#: What declares several arrays from one call, per kind of declaration. A
#: function has no ``multi_output`` (``_keys.FUNCTION_KEYS``): its arrays are
#: the caller's, written through out-params. A kind absent here has neither.
_SEVERAL_ARRAYS: dict[str, str] = {
    "method": (
        "A method returns several arrays from one call with "
        "variable_output = true and multi_output (--variable-output "
        "--multi-output TYPE): out_type, else return_type, is the first "
        "array's element type, each multi_output entry the next one's."
    ),
    "function": (
        "A function fills several arrays the caller passes in, each a "
        "param with out = true (--out-param name:TYPE[])."
    ),
}


def result_field_array_hint(ctype: str, face: str) -> str:
    """Where an array spelled as a ``result_fields`` type belongs, or ``""``.

    A result field is one scalar member of a C struct, so ``float[]`` there
    is refused. The author who wrote it wants several arrays from one call,
    which jm already declares another way, and the bare "unknown type" did not
    say so. Both refusals append this: the manifest's
    (``_config._result_field_errors``) and ``--result-field``'s
    (``_record.parse_result_field``).

    Parameters
    ----------
    ctype : str
        The refused field type, as written.
    face : str
        ``"method"`` or ``"function"``: what the field was declared on, since
        the two declare several arrays differently. Any other value (a
        capsule, handle or composer method, which has neither way) gets no
        hint.

    Returns
    -------
    str
        One line naming the keys and flags to use, or ``""`` when *ctype* is
        no array or *face* has no way to declare several.

    Examples
    --------
    >>> "multi_output" in result_field_array_hint("uint64_t[]", "method")
    True
    >>> "--out-param" in result_field_array_hint("uint64_t[]", "function")
    True
    >>> result_field_array_hint("uint64_t[]", "")
    ''
    >>> result_field_array_hint("wat_t", "method")
    ''
    """
    way = _SEVERAL_ARRAYS.get(face, "")
    if not way or not is_array_param_type(ctype):
        return ""
    return f"A result field is a scalar. {way}"


#: Element type -> NPY enum for a FIXED-length state array ``T[N]``, whose
#: getter hands the field out as an ndarray.
#:
#: The array-parameter table plus the two elements a fixed state array has
#: always accepted beyond it: ``int`` (its width is fixed by the struct, so
#: the platform-width objection to ``int[]`` params does not apply) and
#: ``long double _Complex``. Derived rather than restated: it was a second
#: hand-written copy in ``_context/_types.py`` that lacked ``size_t`` and
#: ``ptrdiff_t``, so ``--state n:size_t[2]`` -- a documented array element --
#: crashed the scaffold with ``KeyError: 'size_t'`` (gh-1514).
STATE_ARRAY_NPY: dict[str, str] = {
    **_CTYPE_TO_NPY,
    "int": "NPY_INT",
    "long double _Complex": "NPY_CLONGDOUBLE",
}

# C type -> canonical dtype name (reverse of the ctype column in _ARRAY_DTYPE).
_CTYPE_TO_DTYPE: dict[str, str] = {
    c_type: dtype for dtype, (c_type, _) in _ARRAY_DTYPE.items()
}

# Maps kind -> Python isinstance target.
#: numpy dtype names that are NOT the `np.` suffix. `np.bool_` is the scalar
#: TYPE; the dtype it makes is named `bool`, and a generated example asserting
#: `dtype('bool_')` therefore failed against the extension jm had just built.
_NP_DTYPE_NAME: dict[str, str] = {"np.bool_": "bool"}

#: numpy scalar types whose dtype name is a platform-dependent ALIAS. `np.uintp`
#: is `uint64` on a 64-bit build and `uint32` on a 32-bit one; `np.clongdouble`
#: is `complex256`, `complex192` or `complex128` depending on the C long double.
#: jm does not depend on numpy, so it cannot resolve these at generation time --
#: and it must not, because the answer belongs to the machine that RUNS the
#: example, not the one that wrote it. Those get an identity comparison instead
#: of a name, which is true everywhere (gh-1212).
_ALIAS_NP_DTYPES: frozenset[str] = frozenset(
    {"np.uintp", "np.intp", "np.clongdouble"}
)


def np_dtype_name(np_type: str) -> str:
    """The name ``numpy.dtype(<np_type>).name`` returns.

    Only meaningful for a type outside :data:`_ALIAS_NP_DTYPES`; an alias has
    no single answer. Gated against numpy itself in
    ``tests/test_gh1212_scaffold_examples_are_green.py``.
    """
    return _NP_DTYPE_NAME.get(np_type, np_type.replace("np.", ""))


def np_dtype_doctest_lines(np_type: str, expr: str = "y.dtype") -> list[str]:
    """The ``>>> y.dtype`` example lines, in a form true on every platform.

    A fixed-width type states its name, which reads as documentation. An alias
    states an identity instead, because no name jm can bake is portable.
    """
    if np_type in _ALIAS_NP_DTYPES:
        return [f"    >>> {expr} == {np_type}", "    True"]
    return [f"    >>> {expr}", f"    dtype('{np_dtype_name(np_type)}')"]


_KIND_PY_ISINSTANCE: dict[str, str] = {
    "float": "float",
    "int": "int",
    "complex": "complex",
    "str": "str",
}

# Maps kind -> Python test input literal.
_KIND_PY_TEST_VAL: dict[str, str] = {
    "float": "1.0",
    "int": "1",
    "complex": "1.0 + 0.0j",
    "str": '"hello"',
}


def record_tuple_build(result_fields: list[dict], accessor: str) -> str:
    """``Py_BuildValue`` arguments for one ``result_fields`` record (gh-598).

    Renders the format string and argument list that turn one C record struct
    into a Python tuple, e.g.::

        "(NN)", PyLong_FromLongLong((long long)_results[_i].idx),
                PyFloat_FromDouble(_results[_i].mag)

    Every field converts through its ``_CTYPE_META["to_py"]`` — the same
    primitive the ``single = true`` record path, scalar returns and property
    getters already use — so a type is converted correctly or not at all.

    This replaced a second, smaller ``_PYBUILD_FMT`` table that mapped a field
    type to a bare format char plus an optional cast, and fell back to
    ``("i", "")`` on a miss. The fallback supplied **no cast**, so an unmapped
    field reached ``Py_BuildValue``'s varargs under an ``int`` format — an ABI
    mismatch rather than a conversion. It did not take a typo to hit: ten types
    registered in ``_CTYPE_META`` were absent from that table, so a plain
    ``ptrdiff_t`` field silently truncated (5000000000 read back as 705032704)
    while compiling without a warning. Five of the ten (``bool``, ``int8_t``,
    ``int16_t``, ``uint8_t``, ``uint16_t``) were *accidentally* correct because
    default argument promotion widens them to ``int``, which is precisely what
    made the gap survive: a test sweeping small integer types comes back green.

    The ``N`` format takes a ``PyObject *`` and **steals** the reference, which
    is the documented idiom for an object constructed in the argument list — so
    the conversions cannot leak, and a NULL from any of them propagates as a
    failed ``Py_BuildValue`` the callers already check.

    Parameters
    ----------
    result_fields : list of dict
        ``[{"name": ..., "type": ...}, ...]``; every type must be registered in
        ``_CTYPE_META`` (``jm apply`` validates this up front, so a ``KeyError``
        here means a caller bypassed that check).
    accessor : str
        C expression for the record being converted, without a trailing dot —
        e.g. ``"_results[_i]"`` or ``"results[i]"``.

    Returns
    -------
    str
        The complete ``Py_BuildValue`` argument text: a quoted format string,
        then one converted field per entry, comma-separated.

    Examples
    --------
    >>> print(record_tuple_build([{"name": "n", "type": "size_t"}], "r[i]"))
    "(N)", PyLong_FromUnsignedLongLong((unsigned long long)r[i].n)
    """
    fmt = "(" + "N" * len(result_fields) + ")"
    items = [
        _CTYPE_META[f["type"]]["to_py"](f"{accessor}.{f['name']}")
        for f in result_fields
    ]
    return ", ".join([f'"{fmt}"'] + items)


# Regex for fixed-size array state types like 'float[64]' or 'double _Complex[32]'.
_ARRAY_RE = _re.compile(r"^(.+)\[(\d+)\]$")


def normalize_array_dtype(s: str) -> str | None:
    """Return the canonical dtype name for s, accepting both dtype and C-type forms.

    Returns None if s is not a recognised dtype or C element type.
    """
    if s in _ARRAY_DTYPE:
        return s
    return _CTYPE_TO_DTYPE.get(s)


def is_array_param_type(ptype: str) -> bool:
    """Return True if ptype is an array parameter spec (ends with '[]')."""
    return ptype.endswith("[]")


def array_param_ndim(ptype: str) -> int:
    """Return the number of ``[]`` an array param type is spelled with.

    gh-2945: counted, not capped at 2 -- a ``float[][][]`` read as 2-D was
    bound as a matrix without a word. :func:`array_type_error` refuses more
    than the two a binding exists for.

    Examples
    --------
    >>> [array_param_ndim(t) for t in ("float[]", "float[][]")]
    [1, 2]
    >>> array_param_ndim("float[][][]")
    3
    """
    ndim = 0
    while ptype.endswith("[]"):
        ptype = ptype[:-2]
        ndim += 1
    return ndim


def array_elem_ctype(ptype: str) -> str:
    """Strip all '[]' suffixes to get the element C type.

    Examples: 'float _Complex[]' -> 'float _Complex'
              'float _Complex[][]' -> 'float _Complex'
    """
    while ptype.endswith("[]"):
        ptype = ptype[:-2]
    return ptype


#: The spelling that works, for an array element that has no numpy dtype
#: (:data:`SUPPORTED_ARRAY_CTYPES`) but is a registered scalar (gh-2132).
_ARRAY_ELEM_ALTERNATIVE: dict[str, str] = {
    "bool": "uint8_t",
    "int": "int32_t",
    "long double _Complex": "double _Complex",
}


def array_type_error(
    ptype: str,
    elements: "frozenset[str]" = frozenset(),
    *,
    allow_2d: bool = False,
) -> str:
    """Why *ptype* cannot be a method's or function's array, or ``""``.

    ONE predicate for every reader of an array spelled in a method's or
    function's ``params`` / ``arg_type`` (gh-1908, gh-2132): ``jm method``,
    ``jm function`` and the manifest's :func:`_config.manifest_type_errors`
    ask it, so a spelling the command line refuses is one ``apply`` refuses
    and a spelling one accepts is one the renderer can bind. Two things
    make a ``T[]`` unbindable and both used to pass silently on one path:

    - ``T[][]``. A method's or function's array is flat: it crosses as a
      pointer and ONE length (``a_len``). The renderer strips every ``[]``,
      so ``float[][]`` bound as 1-D and flattened a (2, 3) array. Only an
      init-param's ``T[][]`` passes two extents.
    - an element with no numpy dtype. The binding indexes
      :data:`SUPPORTED_ARRAY_CTYPES`, and ``bool[]`` / ``int[]`` /
      ``long double _Complex[]`` are not in it, so the render died with a
      bare ``KeyError`` after the row was saved.

    A non-array spelling is not this predicate's question.

    Parameters
    ----------
    ptype : str
        The declared type, e.g. ``"float[]"``.
    elements : frozenset of str, optional
        Element names the caller accepts besides the numpy ones -- a
        method's declared records.
    allow_2d : bool, optional
        A constructor's ``T[][]`` passes two extents, so an init-param
        takes it; the element rule still holds (gh-2132).

    Returns
    -------
    str
        The reason, naming the spelling that works; ``""`` when *ptype* is
        not an array or is a usable one.

    Examples
    --------
    >>> array_type_error("float[]"), array_type_error("double")
    ('', '')
    >>> array_type_error("float[][]").startswith("'float[][]' is 2-D")
    True
    >>> "use 'uint8_t[]'" in array_type_error("bool[]")
    True
    >>> array_type_error("rows_t[]", frozenset({"rows_t"}))
    ''
    >>> array_type_error("float[][]", allow_2d=True)
    ''
    >>> array_type_error("float[][][]", allow_2d=True).split(",")[0]
    "'float[][][]' is 3-D"
    """
    if not is_array_param_type(ptype):
        return ""
    elem = array_elem_ctype(ptype)
    ndim = array_param_ndim(ptype)
    if ndim > 2:
        return (
            f"'{ptype}' is {ndim}-D, and no binding takes more than two"
            f" dimensions. Declare '{elem}[]' and pass the shape as scalar"
            " parameters."
        )
    if ndim == 2 and not allow_2d:
        return (
            f"'{ptype}' is 2-D, and a method's or function's array is flat:"
            f" it crosses as a pointer and one length. Declare"
            f" '{elem}[]' (the C function is passed the pointer and its length); a"
            " 2-D array is a constructor's, as an --init-param."
        )
    if elem in SUPPORTED_ARRAY_CTYPES or elem in elements:
        return ""
    use = _ARRAY_ELEM_ALTERNATIVE.get(elem)
    if use:
        advice = f"; use '{use}{ptype[len(elem) :]}' instead.\n"
    elif elem in _CTYPE_META:
        advice = ".\n"
    else:
        advice = f"; '{elem}' is not a supported type.\n"
    return (
        f"'{ptype}' has no numpy dtype for its element '{elem}'{advice}"
        f"Supported element types: "
        f"{', '.join(sorted(SUPPORTED_ARRAY_CTYPES))}"
    )


def parse_out_type(out_type: str) -> tuple[str, str | None]:
    """Parse an out_type value and return (c_element_type, len_param_or_None).

    Accepts two forms:
      - bare C type:           ``"double"``    → ``("double", None)``
      - numpy dtype + scalar:  ``"float64[M]"`` → ``("double", "M")``

    The ``[name]`` suffix names the scalar C parameter whose runtime value
    is used as the output-array length.  The dtype prefix (``float64``,
    ``uint32``, etc.) is resolved via ``_ARRAY_DTYPE``; bare C types
    (``double``, ``float``) are accepted directly via ``_CTYPE_TO_NPY``.
    """
    m = _re.fullmatch(r"(.+?)\[([A-Za-z_][A-Za-z_0-9]*)\]", out_type)
    if m:
        base, param_name = m.group(1), m.group(2)
        if base in _ARRAY_DTYPE:
            c_type = _ARRAY_DTYPE[base][0]
        elif base in _CTYPE_TO_NPY:
            c_type = base
        else:
            c_type = base
        return c_type, param_name
    return out_type, None


def _join_fmt_with_optional(fmt_chars: list[str], params: list[dict]) -> str:
    """Join PyArg format chars, inserting ``|`` before the first optional param.

    A param dict with a truthy ``default`` key is *optional* (omitting the arg
    yields the default). The ``|`` marker in a ``PyArg_ParseTuple[AndKeywords]``
    format separates required from optional, so every optional param must follow
    all required ones — the same constraint Python enforces as "a non-default
    parameter cannot follow a default one". Each param contributes exactly one
    format char (an array param is a single ``O``), so param index == fmt index.

    Raises ``ValueError`` if a required param follows a defaulted one.
    """
    # gh-1271: `default = ""` is read as ABSENT, and that is the right reading
    # -- it is how every manifest spells "no default". But a `const char *`
    # author reaches for it meaning the empty *string*, and what they got was
    # the refusal below, two parameters later, naming a different parameter.
    # Say it where it was written, and name the spelling that works.
    for p in params:
        if "default" in p and not str(p.get("default") or "").strip():
            raise ValueError(
                f"parameter '{p['name']}': `default = \"\"` is read as NO "
                "default, so the parameter stays required.\n"
                "Drop the key if that is what you meant. For an empty string "
                "default, quote it as C:\n"
                f'    {{ name = "{p["name"]}", type = "{p.get("type", "const char *")}", '
                "default = '\"\"' }\n"
                "For an omittable string whose absence means NULL, write "
                '`default = "NULL"` -- the parameter then takes `str | None`.'
            )
    first_opt = next(
        (
            i
            for i, p in enumerate(params)
            if p.get("default") not in (None, "")
        ),
        None,
    )
    if first_opt is None:
        return "".join(fmt_chars)
    for p in params[first_opt:]:
        if p.get("default") in (None, ""):
            raise ValueError(
                f"parameter '{p['name']}' has no default but follows a "
                "defaulted parameter; defaulted parameters must come last"
            )
    return (
        "".join(fmt_chars[:first_opt]) + "|" + "".join(fmt_chars[first_opt:])
    )


def is_string_enum_type(ptype: str) -> bool:
    """Return True if ptype is a string-enum spec ('string_enum:a,b,...')."""
    return ptype.startswith("string_enum:")


def string_enum_choices(ptype: str) -> list[str]:
    """Return the ordered choice list from a 'string_enum:a,b,...' type.

    A choice may carry the C constant it binds to, ``auto=X_AUTO``
    (gh-1450); the constant is not part of the choice.

    >>> string_enum_choices("string_enum:a,b")
    ['a', 'b']
    >>> string_enum_choices("string_enum:auto=X_AUTO,f32=X_F32")
    ['auto', 'f32']
    """
    return [
        c.split("=", 1)[0] for c in ptype[len("string_enum:") :].split(",")
    ]


def enum_literal(choices: Iterable[str]) -> str:
    """The ``.pyi`` annotation of a parameter that takes one of *choices*.

    The one spelling of an enum-backed parameter on every face (gh-2736):
    an init param's ``string_enum:`` type, a property decoding through an
    ``[[enum]]``, and a method's, module function's or handle's
    ``enum = "<name>"`` parameter all take a choice STRING, so a stub that
    says ``str`` accepts a typo the binding refuses, and a caller deriving
    values from the annotation cannot find the legal ones. With no choices
    known (an undeclared enum, which the binding refuses elsewhere) the
    annotation stays ``str``, since ``Literal[]`` is not a type.

    Examples
    --------
    >>> enum_literal(["le", "be"])
    'Literal["le", "be"]'
    >>> enum_literal([])
    'str'
    """
    names = list(choices)
    if not names:
        return "str"
    return "Literal[" + ", ".join(f'"{c}"' for c in names) + "]"


def string_enum_spec_error(ptype: str) -> "str | None":
    """Why a ``string_enum:`` spec cannot be read, or ``None`` (gh-2744).

    Each choice either binds a C constant (``name=CONST``) or none does; a
    spec that mixes the two has no meaning, because
    :func:`string_enum_constants` would index a constant that is not there.
    The usual cause is an init param default written where the choice list
    is read: ``kind:string_enum:lo,hi=lo`` binds ``hi`` to ``lo``, and the
    default belongs after a third ``:``.

    >>> string_enum_spec_error("string_enum:a,b") is None
    True
    >>> string_enum_spec_error("string_enum:auto=X_AUTO,f32=X_F32") is None
    True
    >>> "'lo' bind none" in string_enum_spec_error("string_enum:lo,hi=lo")
    True
    """
    parts = ptype[len("string_enum:") :].split(",")
    bound = [p for p in parts if "=" in p]
    if not bound or len(bound) == len(parts):
        return None
    bare = [p for p in parts if "=" not in p]
    return (
        "string_enum choices must all bind a C constant or none may: "
        f"{', '.join(repr(p) for p in bare)} bind none, "
        f"{', '.join(repr(p) for p in bound)} bind a constant. "
        "A default goes after a third ':', as in "
        "'name:string_enum:lo,hi:lo'."
    )


def string_enum_constants(ptype: str) -> "list[str] | None":
    """The C constant each choice binds to, or ``None`` (gh-1450).

    ``None`` is the contract every enum had before: the choice's POSITION is
    the C int. A spec carries constants only when its ``[[enum]]`` declared
    ``enumerators`` -- see :func:`make_string_enum`.

    >>> string_enum_constants("string_enum:a,b") is None
    True
    >>> string_enum_constants("string_enum:auto=X_AUTO,f32=X_F32")
    ['X_AUTO', 'X_F32']
    """
    parts = ptype[len("string_enum:") :].split(",")
    if not any("=" in p for p in parts):
        return None
    return [p.split("=", 1)[1] for p in parts]


def make_string_enum(
    choices: "list[str]", constants: "list[str] | None" = None
) -> str:
    """The ``string_enum:`` spec for *choices*, carrying *constants* if any.

    The one writer of the spelling :func:`string_enum_choices` and
    :func:`string_enum_constants` read.

    >>> make_string_enum(["a", "b"])
    'string_enum:a,b'
    >>> make_string_enum(["auto", "f32"], ["X_AUTO", "X_F32"])
    'string_enum:auto=X_AUTO,f32=X_F32'
    """
    if constants:
        return "string_enum:" + ",".join(
            f"{c}={k}" for c, k in zip(choices, constants)
        )
    return "string_enum:" + ",".join(choices)


def is_enum_ref(ptype: str) -> bool:
    """Return True if ptype references a named ``[[enum]]`` ('enum:<name>').

    The single-source-of-truth form: instead of inlining the choices on every
    parameter (``string_enum:tone,noise,…``), a parameter names a top-level
    ``[[enum]]`` table once and refers to it (``enum:wfm_type``). The config
    layer resolves the reference to the equivalent ``string_enum:`` spec, so
    every downstream consumer (choice flags, stubs, C state) is unchanged.
    """
    return ptype.startswith("enum:")


def enum_ref_name(ptype: str) -> str:
    """Return the enum name from an 'enum:<name>' reference."""
    return ptype[len("enum:") :]


def enum_spelling_hint(ctype: str, use: str) -> str:
    r"""The line a type refusal appends when the refused type is an enum.

    gh-2652. An enum reaches jm by two spellings that are not
    interchangeable: an init_param writes it in ``type`` (``enum:<name>``
    or an inline ``string_enum:a,b``), while a property, a method param
    and a module-function param write ``type = "int"`` plus a separate
    ``enum = "<name>"`` key (docs/types.md, "Enum params: which spelling
    goes where"). An author who reaches for the init_param spelling one
    table over was refused with a list of scalar types and nothing to act
    on -- doppler fell back to an int property that way. Every refusal on
    a ``--type``-like surface therefore asks this one function, so the
    surfaces cannot drift into naming different routes, or none.

    The hint says two things. For an inline ``string_enum:`` list it
    first gives the top-level ``[[enum]]`` table to declare, with the
    refused choices already filled in, because every non-init_param
    surface decodes through a *named* enum and an inline list has no
    spelling there. Then it gives *use*: the surface's own spelling, with
    the enum's name substituted where *use* writes ``<enum>``.

    Parameters
    ----------
    ctype : str
        The type spelling that was refused. Recognised as an enum when it
        is an ``enum:<name>`` reference, a ``string_enum:a,b`` list, or the
        bare word ``enum`` / ``string_enum`` -- what a ``name:type:default``
        split leaves when the author wrote ``k:enum:win``.
    use : str
        How the refusing surface spells an enum, e.g.
        ``"--type enum:<enum>"``. Every ``<enum>`` in it is replaced by the
        enum's name when the refused type carries one, and left as the
        placeholder otherwise.

    Returns
    -------
    str
        ``""`` when *ctype* is not an enum spelling, so a caller appends
        it unconditionally; otherwise the hint, starting with a newline.

    Examples
    --------
    >>> enum_spelling_hint("double", "--type enum:<enum>")
    ''
    >>> print(enum_spelling_hint("enum:win", "--type enum:<enum>"))
    <BLANKLINE>
    For an enum, use: --type enum:win
    >>> print(enum_spelling_hint("string_enum:hann,flat", "--enum <enum>"))
    <BLANKLINE>
    An inline string_enum: list has no spelling here; declare a top-level
    [[enum]] in just-makeit.toml and name it:
      [[enum]]
      name = "<enum>"
      values = ["hann", "flat"]
    For an enum, use: --enum <enum>
    >>> enum_spelling_hint("enum", "x").endswith("use: x")
    True
    """
    bare = ctype in ("enum", "string_enum")
    if not (bare or is_enum_ref(ctype) or is_string_enum_type(ctype)):
        return ""
    name = enum_ref_name(ctype) if is_enum_ref(ctype) else ""
    declare = ""
    if is_string_enum_type(ctype) or ctype == "string_enum":
        choices = (
            string_enum_choices(ctype) if is_string_enum_type(ctype) else []
        )
        values = ", ".join(f'"{c}"' for c in choices if c) or "..."
        declare = (
            "\nAn inline string_enum: list has no spelling here; declare a "
            "top-level\n[[enum]] in just-makeit.toml and name it:\n"
            '  [[enum]]\n  name = "<enum>"\n'
            f"  values = [{values}]"
        )
    return (
        f"{declare}\nFor an enum, use: "
        f"{use.replace('<enum>', name or '<enum>')}"
    )


def param_enum_spelling_error(pname: str, ptype: str) -> str:
    r"""Refuse an init_param enum spelling on a method or function param.

    gh-2737. A method's, view method's or module function's ``params`` row
    spells an enum as ``type = "int"`` plus ``enum = "<name>"``; the
    ``type = "enum:<name>"`` / ``type = "string_enum:a,b"`` spellings are
    an init_param's (docs/types.md, "Enum params: which spelling goes
    where"). gh-1021 refused the first, at render, on one method path; the
    second passed ``apply``'s load check and reached ``_CTYPE_META`` in
    every method shape and every function, a ``KeyError`` naming only the
    string -- after a header warning had printed it as a C type.

    The one sentence for both places that ask: ``apply``'s load check
    (``_config.manifest_type_errors``) and the one tuple-parse slot every
    face reaches (``_context._parse.scalar_arg_c``), for an entry point that
    renders without loading through ``apply``.

    Parameters
    ----------
    pname : str
        The parameter's name.
    ptype : str
        Its declared ``type``.

    Returns
    -------
    str
        ``""`` unless *ptype* is an enum spelling; otherwise the refusal,
        ending with :func:`enum_spelling_hint`'s row that works.

    Examples
    --------
    >>> param_enum_spelling_error("n", "int")
    ''
    >>> print(param_enum_spelling_error("kind", "enum:kindE"))
    param 'kind': `type = "enum:kindE"` is the init_param spelling and is not read on a method or function parameter, which takes its enum by name.
    For an enum, use: { name = "kind", type = "int", enum = "kindE" }
    >>> print(param_enum_spelling_error("m", "string_enum:a,b"))
    ... # doctest: +ELLIPSIS
    param 'm': ...
    [[enum]] in just-makeit.toml and name it:
      [[enum]]
      name = "<enum>"
      values = ["a", "b"]
    For an enum, use: { name = "m", type = "int", enum = "<enum>" }
    """
    hint = enum_spelling_hint(
        ptype, f'{{ name = "{pname}", type = "int", enum = "<enum>" }}'
    )
    if not hint:
        return ""
    return (
        f"param '{pname}': `type = \"{ptype}\"` is the init_param spelling"
        " and is not read on a method or function parameter, which takes"
        f" its enum by name.{hint}"
    )


# gh-543: the container property kinds. A property whose `type` is one of
# these is backed by an iteration protocol the core implements (count/key/value
# accessors) rather than by a scalar C value, so it never reaches _CTYPE_META.
CONTAINER_KINDS: tuple[str, ...] = ("dict", "list", "tuple")

# The element type that means "the core hands back a PyObject * itself". The
# escape hatch for values jm cannot type statically -- e.g. a value whose
# Python type is chosen by a type code stored in the file being read.
OBJECT_VALUE_TYPE = "object"


# gh-2347: a property whose value crosses the ABI as JSON text. Its C getter
# returns a malloc'd `char *` that the binding parses with `json.loads` and
# frees, so a core already holding a structured document (a SigMF sidecar's
# annotations) hands Python the structure without a second reader. Not a
# container kind: no count/key/value protocol backs it.
JSON_KIND = "json"

#: The one C return type a `json` property's getter has. Owned by the binding:
#: the getter allocates it with `malloc` and the generated glue `free`s it.
JSON_GETTER_CTYPE = "char *"

#: The names a `json` property's `py_type` may use: builtin generics and
#: `Any`, the one `typing` name every generated stub already imports on use.
JSON_PY_TYPE_NAMES = frozenset(
    {"Any", "None", "bool", "dict", "float", "int", "list", "str", "tuple"}
)


def is_json_type(ctype: str) -> bool:
    """Return True if ctype names the JSON property kind (gh-2347).

    >>> is_json_type("json")
    True
    >>> is_json_type("dict")
    False
    """
    return ctype == JSON_KIND


def json_py_type_error(py_type: str) -> str:
    """Why *py_type* cannot annotate a `json` property, or ``""`` (gh-2347).

    It lands in the ``.pyi`` verbatim, so it must be an expression of
    :data:`JSON_PY_TYPE_NAMES` alone: a name the stub does not import would
    leave a stub that does not type-check.

    >>> json_py_type_error("list[dict[str, Any]]")
    ''
    >>> json_py_type_error("Sequence[int]")
    "names 'Sequence', which a generated stub does not import"
    >>> json_py_type_error("list[")
    'is not a Python type expression'
    >>> json_py_type_error("dict[str, Any] | None")
    ''
    >>> json_py_type_error("os.system('x')")
    'is not a Python type expression'
    """
    import ast

    try:
        tree = ast.parse(py_type, mode="eval")
    except SyntaxError:
        return "is not a Python type expression"
    allowed = (ast.Expression, ast.Name, ast.Subscript, ast.Tuple, ast.Load)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if node.id not in JSON_PY_TYPE_NAMES:
                return (
                    f"names '{node.id}', which a generated stub does not "
                    f"import"
                )
        elif isinstance(node, ast.BinOp):
            if not isinstance(node.op, ast.BitOr):
                return "is not a Python type expression"
        elif isinstance(node, ast.BitOr):
            pass
        elif isinstance(node, ast.Constant):
            if node.value is not None and node.value is not Ellipsis:
                return "is not a Python type expression"
        elif not isinstance(node, allowed):
            return "is not a Python type expression"
    return ""


def is_container_type(ctype: str) -> bool:
    """Return True if ctype names a container property kind (gh-543).

    >>> is_container_type("dict")
    True
    >>> is_container_type("double")
    False
    """
    return ctype in CONTAINER_KINDS


def is_valid_value_type(vtype: str) -> bool:
    """Return True if vtype is a legal container element type (gh-543).

    Either a scalar jm type -- jm emits the conversion itself -- or the
    ``object`` escape hatch, where the core returns a ``PyObject *``.

    >>> is_valid_value_type("const char *")
    True
    >>> is_valid_value_type("object")
    True
    >>> is_valid_value_type("double[]")
    False
    """
    return vtype == OBJECT_VALUE_TYPE or vtype in _CTYPE_META


def parse_array_type(ctype: str) -> tuple[str, int] | None:
    """Return (elem_ctype, size) if ctype is a valid array type, else None.

    Valid: 'float[64]', 'double _Complex[32]', 'int32_t[128]'
    The element type must be a key in _CTYPE_META.
    """
    m = _ARRAY_RE.match(ctype.strip())
    if not m:
        return None
    elem = m.group(1).rstrip()
    if elem not in _CTYPE_META:
        return None
    return (elem, int(m.group(2)))


def is_valid_type(ctype: str) -> bool:
    """Return True for scalar types in _CTYPE_META or array types like float[64]."""
    return ctype in _CTYPE_META or parse_array_type(ctype) is not None


def state_default(ctype: str) -> str:
    """The default a state field takes when its declaration names none.

    ``""`` for a fixed array (always zero-initialised), the registered zero
    literal for a scalar, and ``""`` for an unregistered spelling, which
    :func:`state_type_error` refuses before anything renders it. Shared by
    the ``--state`` flag and a manifest ``[[<obj>.state]]`` entry, whose
    ``default`` key the manifest writer already treats as optional.

    >>> state_default("double"), state_default("float[8]")
    ('0.0', '')
    """
    if parse_array_type(ctype) is not None:
        return ""
    return _CTYPE_META.get(ctype, {}).get("zero", "")


#: Types registered in ``_CTYPE_META`` that a STATE field may not have,
#: scalar or as the element of a fixed ``T[N]``, and why (gh-1514).
#:
#: A string has no lifetime story in a state struct. The binding parses it
#: with ``s``/``z``, which hands over a pointer into the caller's ``str``;
#: storing it leaves the struct pointing at freed memory the moment that
#: string is collected. The scaffold made it worse on every face: the C test
#: assigned an integer (``-Wint-conversion``, an error on GCC 14+), and the
#: getter passed a ``NULL`` default to ``PyUnicode_FromString``, which
#: segfaulted the generated Python suite. ``docs/types.md`` has always said
#: this type is legal as an init-param and not as a state field; nothing
#: enforced it.
_STATE_REFUSED: dict[str, str] = {
    "const char *": (
        "a string has no lifetime in a state struct: the binding would store"
        " a pointer into the caller's Python str. Take it as an init param"
        " (--init-param NAME:'const char *') and keep what create() derives"
        " from it in state, or declare an opaque field (`opaque = true` on"
        ' the [[<obj>.state]] entry, e.g. type = "char *") and strdup/free'
        " it in your _core.c create()/destroy()."
    ),
}


def state_type_error(name: str, ctype: str) -> str | None:
    """Why *ctype* cannot be the type of state field *name*; ``None`` if it can.

    The one answer every path that declares state asks -- ``--state`` on
    ``new``/``object``/``add``, and a manifest ``[[<obj>.state]]`` entry
    reaching :func:`just_makeit._context._state.make_state_ctx` through
    ``apply`` -- so the CLI and the manifest cannot disagree about what a
    state field may be.

    A scalar must be registered in ``_CTYPE_META``; a fixed array ``T[N]``
    must have an element in ``STATE_ARRAY_NPY``, because its getter hands
    the field out as an ndarray of that dtype. On top of that, the types in
    ``_STATE_REFUSED`` are registered (they are legal elsewhere) but refused
    here, as a scalar and as an element alike, with the reason and what to
    write instead.

    Parameters
    ----------
    name : str
        The state field's name, used only in the message.
    ctype : str
        The declared type spelling, e.g. ``"double"`` or ``"float[64]"``.

    Returns
    -------
    str or None
        A complete, actionable error message, or ``None`` when the type is
        a legal state type.

    Examples
    --------
    >>> state_type_error("g", "double") is None
    True
    >>> state_type_error("taps", "size_t[4]") is None
    True
    >>> print(state_type_error("w", "unsigned").splitlines()[0])
    unsupported type 'unsigned' for state field 'w'.
    >>> state_type_error("name", "const char *").split(":")[0]
    "state field 'name' cannot be 'const char *'"
    >>> state_type_error("names", "const char *[2]").split(":")[0]
    "state field 'names' cannot be 'const char *[2]'"
    >>> print(state_type_error("flags", "bool[4]").splitlines()[0])
    'bool' is not a fixed state-array element (state field 'flags').
    """
    arr = parse_array_type(ctype)
    elem = arr[0] if arr is not None else ctype
    if elem in _STATE_REFUSED:
        return (
            f"state field '{name}' cannot be '{ctype}': {_STATE_REFUSED[elem]}"
        )
    if arr is not None and elem not in STATE_ARRAY_NPY:
        legal = ", ".join(sorted(STATE_ARRAY_NPY))
        return (
            f"'{elem}' is not a fixed state-array element "
            f"(state field '{name}').\n"
            f"Element types: {legal}\n"
            f"For flags, use uint8_t[N] and read each byte as a bool."
        )
    if is_valid_type(ctype):
        return None
    legal = ", ".join(sorted(set(_CTYPE_META) - set(_STATE_REFUSED)))
    # gh-2652: a state field holding an enum is its C int; the string is
    # a property's (or an init_param's) presentation of it.
    return (
        f"unsupported type '{ctype}' for state field '{name}'.\n"
        f"State types: {legal}\n"
        f"Array syntax: type[N]  e.g. float[64]"
        + enum_spelling_hint(
            ctype,
            f"--state {name}:int (a state field keeps the enum's C int),\n"
            f"  then read it as the name with\n"
            f"  just-makeit property <obj> {name} --field --type enum:<enum>",
        )
    )


#: Kinds of registered type an object's step() may not carry, as a scalar or
#: as the element of ``T[]``, and why (gh-1884). Keyed on ``kind`` rather than
#: on a spelling, so a type registered later under one of these kinds is
#: refused with no edit here.
#:
#: A string has no per-sample meaning, and every scaffold that took one was
#: broken while ``jm`` exited 0: ``steps()`` maps the element to
#: ``NPY_OBJECT`` and hands the kernel each slot's ``PyObject *`` as a
#: ``const char *``; a generator's stub returns ``NULL``, which the binding
#: passes to ``PyUnicode_FromString`` and the generated suite segfaults; a
#: processor's generated tests compare ``dtype('O')`` with ``str`` and fail.
_STEP_REFUSED_KINDS: dict[str, str] = {
    "str": (
        "a step() type is one sample, and steps() moves a block of them as an"
        " ndarray, which has no dtype for a C string. Take text as an init"
        " param (--init-param NAME:'const char *') or as a method param"
        " (jm method OBJ NAME --param NAME:'const char *')."
    ),
}

#: Every registered type an object's step() may carry, as a scalar and as the
#: element of ``T[]``: :data:`SUPPORTED_TYPES` less the kinds in
#: :data:`_STEP_REFUSED_KINDS`.
STEP_TYPES: frozenset[str] = frozenset(
    t for t, m in _CTYPE_META.items() if m["kind"] not in _STEP_REFUSED_KINDS
)


def step_type_error(what: str, ctype: str) -> str | None:
    """Why *ctype* cannot be an object's step() type; ``None`` if it can.

    The one answer every face that declares an object's step input or output
    asks (gh-1884): ``--arg-type`` / ``--return-type`` on ``jm new`` and
    ``jm object`` (a ``--preset`` expands into those flags, and a module
    object is parsed by the same loop), a component's ``arg_type`` /
    ``return_type`` in the manifest, which
    ``_config.manifest_type_errors`` checks before ``apply`` writes
    anything, and the render every step passes through. Two copies of this
    check in the command lines accepted any registered type, including the
    string the docs had always said was refused.

    Legal: ``void``; a type in :data:`STEP_TYPES`; and ``T[]`` with ``T`` in
    :data:`STEP_TYPES`. Whether a pair of them makes sense together (an array
    return needs an array input) is the caller's question, not this one's.

    Parameters
    ----------
    what : str
        Names the slot, opening the message: the flag (``"--arg-type"``) on
        the command line, the component and key (``"'cc' arg_type"``) in
        the manifest.
    ctype : str
        The declared spelling, e.g. ``"float _Complex"`` or ``"int16_t[]"``.

    Returns
    -------
    str or None
        A complete message for one ``error:`` line (a second line lists the
        legal types when the spelling is unknown), or ``None`` when the type
        is a legal step type.

    Examples
    --------
    >>> step_type_error("--arg-type", "float _Complex") is None
    True
    >>> step_type_error("--arg-type", "int16_t[]") is None
    True
    >>> step_type_error("--return-type", "void") is None
    True
    >>> step_type_error("--arg-type", "const char *").split(":")[0]
    "--arg-type 'const char *' cannot be an object's step() type"
    >>> step_type_error("'cc' arg_type", "const char *[]").split(":")[0]
    "'cc' arg_type 'const char *[]' cannot be an object's step() type"
    >>> print(step_type_error("--arg-type", "unsigned").splitlines()[0])
    --arg-type 'unsigned' is not a supported scalar type.
    >>> print(step_type_error("--arg-type", "unsigned[]").splitlines()[0])
    --arg-type array element type 'unsigned' is not supported.
    """
    is_array = ctype.endswith("[]")
    elem = ctype[:-2] if is_array else ctype
    kind = _CTYPE_META.get(elem, {}).get("kind")
    if kind in _STEP_REFUSED_KINDS:
        return (
            f"{what} '{ctype}' cannot be an object's step() type: "
            f"{_STEP_REFUSED_KINDS[kind]}"
        )
    if ctype == "void" or elem in STEP_TYPES:
        return None
    legal = ", ".join(sorted(STEP_TYPES))
    if is_array:
        return (
            f"{what} array element type '{elem}' is not supported.\n"
            f"Supported element types: {legal}"
        )
    return (
        f"{what} '{ctype}' is not a supported scalar type.\n"
        f"Supported: void, {legal}"
    )


# The Python *builtin* a scalar C value crosses back as. A scalar getter
# returns PyFloat_FromDouble / PyLong_From… — a Python float/int, NOT a numpy
# scalar — so a scalar `.pyi` annotation must be the builtin. (Arrays are a
# separate case: they cross as NDArray[np.<dtype>], using `py_type`.) Keyed on
# `kind` so every scalar of a kind maps identically.
_KIND_TO_PY: dict[str, str] = {
    "float": "float",
    "int": "int",
    "complex": "complex",
    "str": "str",
}


def scalar_py_annotation(ctype: str) -> str:
    """Python-type annotation for a SCALAR C value (gh-… stub conformance).

    The single source of truth for "what Python type does a scalar getter
    return / a scalar ctor param accept". The runtime hands back a Python
    builtin, so annotating a scalar as its numpy dtype (``np.float64``) both
    mis-describes the type and, with a plain default like ``= 1.0``, is an
    outright mypy error (``float`` is not ``float64``). Arrays keep the numpy
    dtype via ``NDArray[...]`` and do not use this.

    >>> scalar_py_annotation("double")
    'float'
    >>> scalar_py_annotation("size_t")
    'int'
    >>> scalar_py_annotation("float _Complex")
    'complex'

    gh-1272: the pseudo-types answer here too. `_stubs._py` already knew both
    (gh-623 spelled a path "for every surface"), and this peer said `Any` --
    so a method parameter jm marshals with `PyUnicode_FSConverter` was
    documented as accepting anything at all.

    >>> scalar_py_annotation("path")
    'str | os.PathLike'
    >>> scalar_py_annotation("bytes")
    'bytes'
    """
    if ctype in PSEUDO_TYPES:
        from . import _coerce as _c

        return _c.PATH_PY_TYPE if ctype == "path" else "bytes"
    if ctype == "void":
        return "None"
    if ctype == "bool":
        return "bool"
    meta = _CTYPE_META.get(ctype)
    return _KIND_TO_PY.get(meta["kind"], "Any") if meta else "Any"
