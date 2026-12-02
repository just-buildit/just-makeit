"""
_app.py — `just-makeit app` command.

Scaffolds a shippable standalone application from an existing component:

    just-makeit app --target c       --object engine --name dsp_tool
    just-makeit app --target console --object engine --name dsp_tool
    just-makeit app --target pep723  --object engine --name dsp_tool

For a scalar ``step(x) -> y`` object, all three targets are generated as
*working* sample-stream tools: a real argument parser (one ``--flag`` per
ctor state var, plus ``--input``/``--output``) and a read -> step() -> write
loop over the object's sample type — no hand-editing required. Extra flags can
be declared with ``--flag name:type[:default[:help]]`` (persisted as
``[[app.flags]]``) and appear in both the C and Python parsers.

Each run declares one more app: an ``[[app]]`` row, keyed by its unique
``name`` (gh-2074), which `jm apply` re-renders (:func:`replay`) and
`jm remove app` takes out (:func:`remove`).

Four I/O shapes are generated: ``scalar`` (``x -> y``), ``blockwise``
(``x[] -> y[]``), ``consumer`` (``x -> void``), and ``generator``
(``void -> y``). ``no_step`` objects and any other shape fall back to an
``<<IMPLEMENT>>`` stub. See ``_app_shape``, which is the authority.

Targets
-------
c        Standalone C executable.  Generates native/src/app/<name>.c and
         an add_executable target in jm's App block of CMakeLists.txt,
         which holds every C app.

console  Python console script.  Generates src/<pkg>/cli.py with argparse
         boilerplate and updates [project.scripts] in pyproject.toml.

pep723   PEP 723 inline-script.  Generates <name>.py in the project root
         with an embedded ``# /// script`` dependency block, runnable via
         ``uv run <name>.py`` without a full install.
"""

from __future__ import annotations

from . import _incpath as INC
from . import _csym as CSYM
from . import _textio

import contextlib
import io
import json
import re
import sys
from pathlib import Path

from . import _config as C
from ._keys import truthy
from ._libwiring import dep_core_libs
from . import _targets
from . import _pythons
from . import _render as R
from . import _report
from . import _types as T
from ._context._diagnostics import WHY_C_ARG, WHY_DECL, WHY_LOCAL
from ._docstring import TRIPLE_QUOTE, class_import_path
from ._object import _fmt_from_import
from ._pyfmt import call_lines, str_kwarg_lines
from ._init import _write as _write_guarded


# gh-1046: one definition, in the module that also has to recognise them
# when deciding which CMake targets are the PROJECT's rather than jm's.
from ._targets import APP_CMAKE_END as _APP_CMAKE_END
from ._targets import APP_CMAKE_SENTINEL as _APP_CMAKE_SENTINEL
from . import _links as LK

_PYTYPE = {
    "float": "float",
    "double": "float",
    "float _Complex": "complex",
    "double _Complex": "complex",
    "int": "int",
    "int8_t": "int",
    "int16_t": "int",
    "int32_t": "int",
    "int64_t": "int",
    "uint8_t": "int",
    "uint16_t": "int",
    "uint32_t": "int",
    "uint64_t": "int",
    "size_t": "int",
}

# C types an app turns into a numeric CLI flag: the ones its Python faces
# read as an int or a float, so the C and Python faces of one app take the
# same flags. Types absent here (complex, string) are not turned into CLI
# flags; their ctor default is used verbatim instead. How the C face reads
# one is `cli_number_c` (gh-2225).
_C_PARSE = frozenset(t for t, py in _PYTYPE.items() if py in ("int", "float"))

# ── checked numeric flags (gh-2225) ──────────────────────────────────────────
# Every generated C command line -- a `jm app` executable and a composer's
# c-face CLI (`_composer.render_cli`) -- reads a numeric flag through these,
# and nothing else parses one. They read the WHOLE argument at the declared
# type or refuse it: text that is not a number, a value past the parse
# type's range (ERANGE), a sign on an unsigned type, or a value outside the
# declared type's `limits` each print `<prog>: --<flag>: <reason>` and exit
# 2, the conventional usage-error status. A bare `(int8_t)strtol(s, NULL,
# 10)` had read `abc` as 0, `300` as 44 and `99999999999999999999` as
# ULLONG_MAX, all with exit status 0.
#
# One definition per helper, emitted into a translation unit only when a flag
# there calls it (`cli_number_helpers`): an uncalled `static` function is
# -Wunused-function, an error under -Werror (gh-1863).
_CLI_INT_C = """\
static long long
jm_cli_int(const char *prog, const char *flag, const char *s, int base,
           const char *type, long long lo, long long hi)
{
    char *end;
    errno = 0;
    long long v = strtoll(s, &end, base);
    if (end == s || *end != '\\0') {
        fprintf(stderr, "%s: %s: '%s' is not an integer\\n", prog, flag, s);
        exit(2);
    }
    if (errno == ERANGE || v < lo || v > hi) {
        fprintf(stderr, "%s: %s: '%s' is out of range for %s [%lld, %lld]\\n",
                prog, flag, s, type, lo, hi);
        exit(2);
    }
    return v;
}
"""

_CLI_UINT_C = """\
static unsigned long long
jm_cli_uint(const char *prog, const char *flag, const char *s, int base,
            const char *type, unsigned long long hi)
{
    char *end;
    errno = 0;
    unsigned long long v = strtoull(s, &end, base);
    if (end == s || *end != '\\0') {
        fprintf(stderr, "%s: %s: '%s' is not an integer\\n", prog, flag, s);
        exit(2);
    }
    /* strtoull negates a leading '-' rather than refusing it: "-1" reads as
     * ULLONG_MAX, with no ERANGE. Only -0 is a value this type holds. */
    int negative = s[strspn(s, " \\t\\n\\v\\f\\r")] == '-' && v != 0;
    if (errno == ERANGE || negative || v > hi) {
        fprintf(stderr, "%s: %s: '%s' is out of range for %s [0, %llu]\\n",
                prog, flag, s, type, hi);
        exit(2);
    }
    return v;
}
"""

_CLI_REAL_C = """\
static double
jm_cli_real(const char *prog, const char *flag, const char *s,
            const char *type)
{
    char *end;
    errno = 0;
    /* A float is read at its own precision, so text that rounds to FLT_MAX
     * is FLT_MAX, and text past it is ERANGE -- as for a double. */
    double v = strcmp(type, "float") ? strtod(s, &end)
                                     : (double)strtof(s, &end);
    if (end == s || *end != '\\0') {
        fprintf(stderr, "%s: %s: '%s' is not a number\\n", prog, flag, s);
        exit(2);
    }
    /* ERANGE past a magnitude of 1 is an overflow; an underflow returns a
     * value no larger than the smallest normal and is kept, as Python's
     * float() keeps it. */
    if (errno == ERANGE && (v > 1.0 || v < -1.0)) {
        fprintf(stderr, "%s: %s: '%s' is out of range for %s\\n", prog, flag,
                s, type);
        exit(2);
    }
    return v;
}
"""

#: Each helper by the name a call spells, in the order they are emitted.
_CLI_NUMBER_FNS = {
    "jm_cli_int": _CLI_INT_C,
    "jm_cli_uint": _CLI_UINT_C,
    "jm_cli_real": _CLI_REAL_C,
}


def cli_number_c(ctype: str, flag: str, text: str, *, base: int = 10) -> str:
    """The C expression reading *text* as a ``--<flag>`` of type *ctype*.

    gh-2225: the one way a generated C command line reads a numeric flag.
    The expression calls a ``jm_cli_*`` helper that returns the value at
    the declared type or exits 2 naming the flag; :func:`cli_number_helpers`
    emits whichever helpers a translation unit's flags call. An integer is
    parsed through a ``long long`` (``strtoll``, or ``strtoull`` when its
    floor is ``0``) and held to its row's ``limits`` -- the ``<stdint.h>``
    / ``<limits.h>`` macros, so the compiler states the range, not jm -- and
    a ``float`` / ``double`` through ``strtof`` / ``strtod``, whose ERANGE
    is the range.

    Parameters
    ----------
    ctype : str
        A numeric ``_CTYPE_META`` key (kind ``int`` or ``float``).
    flag : str
        The flag's name without its ``--``; the refusal names ``--<flag>``.
    text : str
        The C expression holding the argument, e.g. ``argv[++i]``.
    base : int, optional
        The integer base ``strtoll`` / ``strtoull`` reads in: 10 for a
        ``jm app`` executable, 0 (``0x`` hex, a leading-``0`` octal) for a
        composer CLI, each the grammar that face has always read.

    Returns
    -------
    str
        A C expression of type *ctype*. ``argv[0]`` must be in scope: it is
        the program name the refusal leads with.

    Examples
    --------
    >>> cli_number_c("int8_t", "gain", "argv[++i]")
    '(int8_t)jm_cli_int(argv[0], "--gain", argv[++i], 10, "int8_t", \
INT8_MIN, INT8_MAX)'
    >>> cli_number_c("size_t", "n", "s", base=0)
    '(size_t)jm_cli_uint(argv[0], "--n", s, 0, "size_t", SIZE_MAX)'
    >>> cli_number_c("float", "fc", "s")
    '(float)jm_cli_real(argv[0], "--fc", s, "float")'
    """
    meta = T._CTYPE_META[ctype]
    head = f'argv[0], "--{flag}", {text}'
    if meta["kind"] == "float":
        return f'({ctype})jm_cli_real({head}, "{ctype}")'
    lo, hi = meta["limits"]
    if lo == "0":
        return f'({ctype})jm_cli_uint({head}, {base}, "{ctype}", {hi})'
    return f'({ctype})jm_cli_int({head}, {base}, "{ctype}", {lo}, {hi})'


def cli_number_helpers(text: str) -> str:
    """The ``jm_cli_*`` definitions *text* calls, or ``""`` for none.

    *text* is the translation unit's generated flag parsing -- every
    expression :func:`cli_number_c` wrote into it. The finished text is
    asked rather than the flags restated, as `_composer._drop_uncalled`
    does (gh-1863): a helper is emitted exactly when a call to it is there.
    The block carries the headers it needs beyond the ``<stdio.h>`` /
    ``<stdlib.h>`` / ``<string.h>`` / ``<stdint.h>`` every face includes,
    and comes before the first call.

    Examples
    --------
    >>> cli_number_helpers("int x = 0;")
    ''
    >>> h = cli_number_helpers(cli_number_c("double", "fs", "s"))
    >>> "jm_cli_real(" in h, "jm_cli_int(" in h
    (True, False)
    """
    called = [
        src
        for fn, src in _CLI_NUMBER_FNS.items()
        if re.search(rf"\b{fn}\(", text)
    ]
    if not called:
        return ""
    head = [
        "/* gh-2225: a numeric flag is read whole, at its declared type, or",
        " * the tool prints `<prog>: --<flag>: <reason>` and exits 2. */",
        "#include <errno.h>",
        "#include <limits.h>",
        "",
    ]
    return "\n".join(head + called)


def _py_default(c_default: str, ctype: str) -> "str | None":
    """Strip C suffixes from a default literal to get a Python literal.

    gh-1043: delegates to the one implementation in `_types`. This copy was
    the CORRECT one of three and the other two shipped `0U` into generated
    Python for months, so it is the copy that moved rather than the answer
    that changed.

    gh-1561: a complex default goes through the complex parser the other
    faces share -- ``0.0 + 0.0 * I`` stripped of suffixes is still C, and
    ``I`` is a NameError in the generated app. ``None`` (no default) when it
    is a C constant Python cannot say.
    """
    if T._CTYPE_META.get(ctype, {}).get("kind") == "complex":
        return T.complex_default_py(c_default)
    return T.strip_c_literal_suffix(c_default)


def _np_dtype(ctype: str) -> str:
    """NumPy dtype string for a scalar C type (e.g. 'float' -> 'np.float32')."""
    return T._CTYPE_META.get(ctype, {}).get("py_type", "np.float32")


def _flag_help(name: str, supplied: str, default) -> str:
    return supplied if supplied else f"{name} (default: {default})"


# ── flag model ───────────────────────────────────────────────────────────────
# A "flag" is a dict {name, type, default, help, ctor}. `ctor=True` means it
# feeds the component constructor (derived from a ctor state var); `ctor=False`
# is an extra [[app.flags]] flag available for custom logic.
def _ctor_flags(cfg: dict, component: str) -> list[dict]:
    """Flags that feed the component constructor, in create() order.

    A constructor's arguments come from `init_params` when the object declares
    them (the awgn/ddc/no_state pattern), and otherwise from the `--state`
    ctor vars (the simple-object pattern) — mirroring how create() is generated
    (gh-184). A string-enum init param becomes a `choice` flag (its C arg is the
    enum index `int`). A param with no CLI form -- an array, a path, a byte
    buffer, a foreign handle -- gets no flag: the app leaves it to the
    binding's default, and the C call passes the seed the smoke test does
    (:func:`_ctor_c_args`). One the binding REQUIRES has no default to leave
    it to, so the app is refused (:func:`_unflagged_required`, gh-2564).
    """
    init = C.init_params(cfg, component)
    if init:
        out = []
        for p in init:
            name, ct, dflt = p[0], p[1], p[2]
            if _no_cli_form(p):
                continue
            if T.is_string_enum_type(ct):
                out.append(
                    {
                        "name": name,
                        "type": "int",
                        "default": dflt,
                        "help": "",
                        "ctor": True,
                        "choices": T.string_enum_choices(ct),
                        # gh-1450: what create() is handed for each choice,
                        # when its `[[enum]]` names C constants.
                        "constants": T.string_enum_constants(ct),
                        # gh-2743: no default means required, as the
                        # binding's constructor requires it -- not the
                        # first choice standing in for a default.
                        "required": not dflt or bool(len(p) > 8 and p[8]),
                    }
                )
            else:
                out.append(_init_param_flag(p))
        return out
    state = cfg.get(component, {}).get("state", [])
    no_ctor = {s["name"] for s in state if truthy(s.get("no_ctor"))}
    out = []
    for n, t, d in C.state_vars(cfg, component):
        if n in no_ctor:
            continue
        out.append(
            {"name": n, "type": t, "default": d, "help": "", "ctor": True}
        )
    return out


def _no_cli_form(p: tuple) -> bool:
    """Whether init param *p* is one no command-line flag can spell.

    An array (gh-2564), a filesystem ``path``, an opaque ``bytes`` buffer
    and a foreign handle (a ``capsule``, or an ``object`` reference, which
    resolves to one) -- every kind but a scalar and a string enum.

    >>> _no_cli_form(("taps", "float[]", "[]"))
    True
    >>> _no_cli_form(("gain", "float", "1.0"))
    False
    """
    ct = p[1]
    return (
        T.is_array_param_type(ct)
        or ct in ("path", "bytes")
        or bool(len(p) > 10 and p[10])
    )


def _unflagged_required(cfg: dict, component: str) -> "list[str]":
    """The constructor parameters *component*'s app cannot supply (gh-2564).

    A parameter with no CLI form (:func:`_no_cli_form`) that the binding
    also cannot do without: an array with neither ``default = "[]"`` nor
    ``optional`` dispatch, a path, a byte buffer, a handle, and every
    ``--array-arg``. The app is regenerated whole, so nothing written into
    it could supply one: the C face would pass the smoke test's ``NULL``
    and the Python face would leave a required argument out.

    >>> cfg = {"o": {"init_params": [
    ...     {"name": "taps", "type": "float[]"},
    ...     {"name": "win", "type": "float[]", "default": "[]"}]}}
    >>> _unflagged_required(cfg, "o")
    ['taps']
    """
    init = C.init_params(cfg, component)
    if init:
        return [
            p[0]
            for p in init
            if _no_cli_form(p)
            and not (T.is_array_param_type(p[1]) and (p[2] or p[6]))
        ]
    return [name for name, _dtype in C.array_args(cfg, component)]


def _value_flag(
    name: str,
    ct: str,
    dflt: str,
    raw: str = "",
    *,
    required: bool,
    ctor: bool,
) -> dict:
    """The flag for one value the app hands its callee (gh-2557, gh-2560).

    One model for every flag whose value is a parameter of the C call --
    an init param of the object (*ctor*) or a parameter of a function app --
    so the C and Python faces agree on it. What the binding does when the
    argument is not passed decides the flag:

    * *required* -- there is no default, so the flag must be given:
      ``required=True`` in Python, and the C app refuses a run without it
      (exit 2 plus usage, as argparse does).
    * a ``default`` Python can spell -- both faces default the flag to it.
    * a ``default_raw`` (*raw*), a ``default`` naming a C constant
      (gh-1488), or no default at all -- Python has no literal for the
      binding's default, so an unset flag is LEFT OUT of the call
      (``omit_unset``) and the binding applies its own; the C app starts the
      flag at that same default (``c_default``): the default, the
      ``default_raw`` expression, or the type's zero.

    Reading ``default`` alone rendered ``size_t n = ;`` in the C app and
    ``noise_hi=None`` in the console script (gh-2557); a function app's C
    tool started every parameter at zero, enforced none and ignored a
    declared default, while its Python face required every one (gh-2560).

    Examples
    --------
    >>> f = _value_flag("hi", "size_t", "", "SIZE_MAX", required=False,
    ...                 ctor=True)
    >>> f["c_default"], f["omit_unset"], f["required"]
    ('SIZE_MAX', True, False)
    >>> f = _value_flag("n", "size_t", "", required=True, ctor=False)
    >>> f["c_default"], f["omit_unset"], f["required"]
    ('0', False, True)
    >>> f = _value_flag("gain", "double", "1.0", required=False, ctor=True)
    >>> f["default"], f["c_default"], f["omit_unset"]
    ('1.0', '1.0', False)
    """
    spellable = bool(dflt) and not T.is_c_only_default(ct, dflt)
    return {
        "name": name,
        "type": ct,
        "default": dflt if spellable else "",
        "c_default": dflt or raw or T._CTYPE_META.get(ct, {}).get("zero", "0"),
        "help": "",
        "ctor": ctor,
        "required": required,
        "omit_unset": not required and not spellable,
        # The C default is an expression Python cannot spell (a
        # `default_raw`, a header constant), written for the binding's
        # translation unit, where Python.h has `<math.h>` in scope.
        "raw": bool(dflt or raw) and not spellable,
    }


def _c_default_headers(flags: list[dict], helpers: str) -> str:
    """*helpers* behind the header a flag's C default needs (gh-2557).

    A ``default_raw`` such as ``NAN`` compiles in the binding because
    Python.h includes ``<math.h>``; the app's translation unit gets the same
    whenever one of its flags starts at such an expression.

    >>> _c_default_headers([{"raw": True}], "")
    '#include <math.h>'
    >>> _c_default_headers([{}], "x")
    'x'
    """
    head = "#include <math.h>" if any(f.get("raw") for f in flags) else ""
    return "\n\n".join(x for x in (head, helpers) if x)


def _init_param_flag(p: tuple) -> dict:
    """The constructor flag for scalar init param *p* (gh-2557).

    >>> _init_param_flag(("hi", "size_t", "", "SIZE_MAX"))["c_default"]
    'SIZE_MAX'
    """
    return _value_flag(
        p[0],
        p[1],
        p[2],
        p[3] if len(p) > 3 else "",
        required=bool(len(p) > 8 and p[8]),
        ctor=True,
    )


def _extra_flags(flags: list[dict] | None) -> list[dict]:
    return [
        {
            "name": f["name"],
            "type": f["type"],
            "default": f.get("default", ""),
            "help": f.get("help", ""),
            "ctor": False,
        }
        for f in flags or []
    ]


# ── Python argparse generation ───────────────────────────────────────────────
def _pystr(value: str) -> str:
    """*value* as a double-quoted Python literal, the spelling ruff keeps.

    ``repr`` single-quotes, and ``ruff format`` rewrites every one of them
    on a project's first run (gh-1478).

    >>> _pystr("fast")
    '"fast"'
    """
    return json.dumps(value, ensure_ascii=False)


def _argparse_block(flags: list[dict]) -> str:
    """Build p.add_argument(...) lines for each flag, indented 4 sp."""
    lines = []
    for f in flags:
        chs = f.get("choices")
        if chs:
            # choice flag: argparse choices=[...], string-valued
            dflt = f["default"] if f["default"] in chs else chs[0]
            # gh-2743: a required choice (no default) has none to start at.
            spec = (
                "required=True"
                if f.get("required")
                else f"default={_pystr(dflt)}"
            )
            helptext = (
                f["help"] or f["name"]
                if f.get("required")
                else _flag_help(f["name"], f["help"], dflt)
            )
            choices_lit = ", ".join(_pystr(c) for c in chs)
            lines.append(
                f"    p.add_argument(\n"
                f'        "--{f["name"]}",\n'
                f"        choices=[{choices_lit}],\n"
                f"        {spec},\n"
                f'        help="{helptext}",\n'
                f"    )"
            )
            continue
        pytype = _PYTYPE.get(f["type"], "str")
        pydef = _py_default(f["default"], f["type"]) if f["default"] else None
        # gh-2557: an unset flag the call leaves out is documented by the
        # binding's own default, the C spelling, not by `None`. gh-2564: a
        # required one has no default to document, as a required choice
        # has none (gh-2743).
        must = bool(f.get("required"))
        helptext = (
            f["help"] or f["name"]
            if must
            else _flag_help(
                f["name"],
                f["help"],
                f["c_default"] if f.get("omit_unset") else pydef,
            )
        )
        if must:
            spec = "required=True"
        elif pydef is None:
            spec = "default=None"
        elif pytype in ("float", "int", "complex"):
            spec = f"default={pydef}"  # bare numeric literal
        else:
            spec = f"default={_pystr(pydef)}"  # quoted string
        lines.append(
            f"    p.add_argument(\n"
            f'        "--{f["name"]}",\n'
            f"        type={pytype},\n"
            f"        {spec},\n"
            f'        help="{helptext}",\n'
            f"    )"
        )
    return "\n".join(lines)


def _py_create(Component: str, flags: list[dict]) -> str:
    """The app's ``obj = <Component>(...)`` from its ctor flags (gh-2557).

    >>> _py_create("G", [{"name": "n", "ctor": True}])
    '    obj = G(n=args.n)'
    """
    ctor = [f for f in flags if f["ctor"]]
    return _py_call(f"    obj = {Component}(", ctor, keyword=True)


def _py_call(head: str, flags: list[dict], *, keyword: bool) -> str:
    """``<head><args>)``, the call a Python app face makes, at 79 columns.

    *head* runs up to the ``(`` at four spaces (``"    obj = G("``,
    ``"    result = fir("``). gh-2514: a long class, function or flag name
    put the one-line call past 79 columns, so it is laid out by
    :func:`_pyfmt.call_lines` from its arguments. A call with a flag Python
    cannot spell unset is already one argument per line
    (:func:`_py_call_args`), which holds at any width.

    >>> _py_call("    result = f(", [{"name": "n"}], keyword=False)
    '    result = f(args.n)'
    """
    if any(f.get("omit_unset") for f in flags):
        return f"{head}{_py_call_args(flags, keyword=keyword)})"
    return call_lines(head, _py_given(flags, keyword=keyword))


def _py_given(flags: list[dict], *, keyword: bool) -> list[str]:
    """The arguments of the flags *flags* passes always: every one but an
    ``omit_unset`` flag's."""
    return [
        (f"{f['name']}=" if keyword else "") + f"args.{f['name']}"
        for f in flags
        if not f.get("omit_unset")
    ]


def _py_call_args(flags: list[dict], *, keyword: bool) -> str:
    """The Python call's arguments, one per flag in *flags*.

    *keyword* spells each as ``name=args.name`` (a constructor, gh-610);
    otherwise positionally, as a function app always has. A flag whose
    default Python cannot spell (``omit_unset``, gh-2557) is passed only
    when it was given, so an unset one leaves the binding its own default
    rather than handing it ``None``. That form is written one argument per
    line with a trailing comma in every bracket: the layout ruff keeps at
    any width (gh-1478), for a call at four spaces, which is where every
    app face embeds it. The names are a list, not a tuple: a one-element
    tuple's comma is syntax, which ruff does not read as a magic one.

    >>> _py_call_args([{"name": "n"}], keyword=False)
    'args.n'
    >>> print("obj = G(" + _py_call_args([
    ...     {"name": "n"},
    ...     {"name": "hi", "omit_unset": True},
    ... ], keyword=True) + ")")
    obj = G(
            n=args.n,
            **{
                k: getattr(args, k)
                for k in [
                    "hi",
                ]
                if getattr(args, k) is not None
            },
        )
    """
    given = _py_given(flags, keyword=keyword)
    unset = [f["name"] for f in flags if f.get("omit_unset")]
    if not unset:
        return ", ".join(given)
    rows = [f"        {g}," for g in given] + [
        "        **{",
        "            k: getattr(args, k)",
        "            for k in [",
        *[f'                "{n}",' for n in unset],
        "            ]",
        "            if getattr(args, k) is not None",
        "        },",
    ]
    return "\n" + "\n".join(rows) + "\n    "


def _np_dtype_of(t: str) -> str:
    """numpy dtype for a scalar or array (``T[]``) type."""
    elem = T.array_elem_ctype(t) if T.is_array_param_type(t) else t
    return _np_dtype(elem)


def _py_read(dtype: str) -> str:
    return (
        f"    if args.input:\n"
        f"        data = np.fromfile(args.input, dtype={dtype})\n"
        f"    else:\n"
        f"        data = np.frombuffer(sys.stdin.buffer.read(), dtype={dtype})"
    )


_PY_WRITE = (
    "    if args.output:\n"
    "        out.tofile(args.output)\n"
    "    else:\n"
    "        sys.stdout.buffer.write(out.tobytes())"
)


# ── exact numeric text (gh-2254) ─────────────────────────────────────────────
# The significant digits that write an IEEE 754 binary real so the decimal
# text reads back to the same bits: C11's FLT_DECIMAL_DIG / DBL_DECIMAL_DIG,
# which C99 (the generated projects' standard) does not define. Keyed by the
# width the type row's `py_type` states, so a real row of another width is a
# KeyError at render time, not lossy text.
_REAL_DIGITS = {32: 9, 64: 17}


def _real_digits(ctype: str) -> int:
    """The digits that write the real *ctype* exactly, from its row's width.

    >>> _real_digits("float"), _real_digits("double")
    (9, 17)
    """
    py_type = T._CTYPE_META[ctype]["py_type"]
    return _REAL_DIGITS[int(py_type.rsplit("float", 1)[1])]


def c_printf(ctype: str) -> "tuple[str, str]":
    """The ``printf`` conversion and cast that write a *ctype* value exactly.

    gh-2254: the one answer for every generated C line that prints a
    numeric value -- a ``jm app`` executable's ``--record`` and a function
    app's result -- derived from the type's ``_CTYPE_META`` row rather
    than a table of its own. An integer is widened to ``long long`` (or
    ``unsigned long long`` when its row's floor is ``0``, the split
    :func:`cli_number_c` reads by), which holds every integer row. A real
    is widened to ``double`` and written with the digits that read back
    to the same bits through ``strtof`` / ``strtod`` -- the parse
    :func:`cli_number_c` emits -- so a recorded value replays as itself.
    ``%g`` kept six digits, so ``0.123456789`` was recorded as
    ``0.123457``.

    Parameters
    ----------
    ctype : str
        A numeric ``_CTYPE_META`` key (kind ``int`` or ``float``).

    Returns
    -------
    tuple of str
        ``(conversion, cast)``: the conversion spec, and the C cast that
        puts the value in the type the conversion reads.

    Examples
    --------
    >>> c_printf("float"), c_printf("double")
    (('%.9g', '(double)'), ('%.17g', '(double)'))
    >>> c_printf("int8_t"), c_printf("size_t")
    (('%lld', '(long long)'), ('%llu', '(unsigned long long)'))
    """
    meta = T._CTYPE_META[ctype]
    if meta["kind"] == "float":
        return f"%.{_real_digits(ctype)}g", "(double)"
    if meta["limits"][0] == "0":
        return "%llu", "(unsigned long long)"
    return "%lld", "(long long)"


# A csv I or Q value, per float sample type: the conversion `c_printf` writes
# the component type with, so each line reads back to the sample's bits
# (gh-2254). `%0.9f` kept nine places after the point, so a cf32 sample
# below 5e-10 -- an ordinary small amplitude -- was written as 0.000000000.
# Both faces spell it with this one conversion: Python's `%` and C's
# `printf` both round correctly, so the two write the same bytes. A
# non-finite sample is the exception printf does not share -- it writes a
# sign-bit NaN as "-nan" where Python's `%` writes "nan" -- so the C face
# writes those through `jm_put_real` (`_WRITE_BLOCK_C`) in Python's spelling.
_CSV_CF32 = c_printf("float")[0]
_CSV_CF64 = c_printf("double")[0]

_PY_PACK_WRITE = (
    "    _st = args.sample_type\n"
    '    if args.file_type == "csv":\n'
    "        _lines = []\n"
    '        if _st == "cf32":\n'
    "            for _z in out:\n"
    f'                _lines.append("{_CSV_CF32},{_CSV_CF32}"'
    " % (_z.real, _z.imag))\n"
    '        elif _st == "cf64":\n'
    "            for _z in out:\n"
    f'                _lines.append("{_CSV_CF64},{_CSV_CF64}"'
    " % (_z.real, _z.imag))\n"
    "        else:\n"
    '            _sc = {"ci32": 2147483647.0, "ci16": 32767.0, "ci8": 127.0}[_st]\n'
    "            for _z in out:\n"
    "                _re = int(min(max(_z.real, -1.0), 1.0) * _sc)\n"
    "                _im = int(min(max(_z.imag, -1.0), 1.0) * _sc)\n"
    '                _lines.append("%d,%d" % (_re, _im))\n'
    '        _buf = ("\\n".join(_lines) + "\\n").encode() if _lines else b""\n'
    "    else:\n"
    '        if _st == "cf32":\n'
    "            _a = out.astype(np.complex64)\n"
    '        elif _st == "cf64":\n'
    "            _a = out.astype(np.complex128)\n"
    "        else:\n"
    "            _iq = np.empty(out.size * 2, dtype=np.float64)\n"
    "            _iq[0::2] = out.real\n"
    "            _iq[1::2] = out.imag\n"
    "            _iq = np.clip(_iq, -1.0, 1.0)\n"
    '            _sc = {"ci32": 2147483647.0, "ci16": 32767.0, "ci8": 127.0}[_st]\n'
    '            _dt = {"ci32": np.int32, "ci16": np.int16, "ci8": np.int8}[_st]\n'
    "            _a = (_iq * _sc).astype(_dt)\n"
    '        if args.endian == "be":\n'
    "            _a = _a.byteswap()\n"
    "        _buf = _a.tobytes()\n"
    "    if args.output:\n"
    '        with open(args.output, "wb") as _f:\n'
    "            _f.write(_buf)\n"
    "    else:\n"
    "        sys.stdout.buffer.write(_buf)"
)


def _py_io_loop(
    shape: str,
    component: str,
    Component: str,
    arg_t: str,
    ret_t: str,
    sample_type: bool = False,
) -> str:
    """4-space-indented Python body for the given object shape."""
    create = "<<py_create>>"
    if sample_type and shape == "generator":
        return "\n".join(
            [
                create,
                "    out = np.asarray(\n"
                "        obj.steps(args.count),\n"
                f"        dtype={_np_dtype(ret_t)},\n"
                "    )",
                _PY_PACK_WRITE,
            ]
        )
    if sample_type and shape == "blockwise":
        return "\n".join(
            [
                _py_read(_np_dtype_of(arg_t)),
                create,
                "    out = np.asarray(\n"
                "        obj.steps(data),\n"
                f"        dtype={_np_dtype_of(ret_t)},\n"
                "    )",
                _PY_PACK_WRITE,
            ]
        )
    if shape == "scalar":
        return "\n".join(
            [
                _py_read(_np_dtype(arg_t)),
                create,
                "    out = np.array(\n"
                "        [obj.step(x) for x in data],\n"
                f"        dtype={_np_dtype(ret_t)},\n"
                "    )",
                _PY_WRITE,
            ]
        )
    if shape == "blockwise":
        return "\n".join(
            [
                _py_read(_np_dtype_of(arg_t)),
                create,
                "    out = np.asarray(\n"
                "        obj.steps(data),\n"
                f"        dtype={_np_dtype_of(ret_t)},\n"
                "    )",
                _PY_WRITE,
            ]
        )
    if shape == "consumer":
        return "\n".join(
            [_py_read(_np_dtype_of(arg_t)), create, "    obj.steps(data)"]
        )
    if shape == "generator":
        return "\n".join(
            [
                create,
                "    out = np.asarray(\n"
                "        obj.steps(args.count),\n"
                f"        dtype={_np_dtype(ret_t)},\n"
                "    )",
                _PY_WRITE,
            ]
        )
    return ""


# ── C generation ─────────────────────────────────────────────────────────────
def _ctor_c_args(flags: list[dict], parsed: bool, seeds: "list[tuple]") -> str:
    """C constructor args, one per create() parameter, in prototype order.

    *seeds* is the component's ``c_create_seeds`` (gh-2564): every
    parameter the prototype declares, with the value the C smoke test
    passes it -- the ONE reading of create()'s parameter list, so the
    app's call cannot drop one, as it dropped an array's pointer and
    length. A parameter with a ctor flag is given the flag: when `parsed`,
    a CLI-parseable one passes its parsed local by name; otherwise (and
    for non-parseable types) the default literal is passed inline
    (commented). A parameter with no flag passes its seed: an omittable
    array's ``NULL, 0``. The trailing `why` (named None) is the caller's
    (:func:`_build_ctx`).

    >>> _ctor_c_args([{"name": "g", "type": "float", "ctor": True}], True,
    ...              [("g", "1.0"), ("taps", "NULL, 0")])
    'g, NULL, 0'
    """
    by_name = {f["name"]: f for f in flags if f["ctor"]}
    parts = []
    for pname, seed in seeds:
        if pname is None:
            continue
        f = by_name.get(pname)
        if f is None:
            parts.append(seed)
        elif parsed and f["type"] in _C_PARSE:
            # gh-1450: a choice flag's local is its INDEX (that is what
            # --record prints through), so a constant-bound one maps it.
            parts.append(
                f"jm_values_{f['name']}[{f['name']}]"
                if f.get("constants")
                else f["name"]
            )
        else:
            parts.append(
                f"/* {f['name']}= */{f.get('c_default') or f['default']}"
            )
    return ", ".join(parts)


def _c_argv_parser(
    name: str,
    flags: list[dict],
    *,
    want_in: bool = True,
    want_out: bool = True,
    want_record: bool = False,
) -> str:
    """Generate the C argv parsing block: typed decls + a strcmp loop, the
    requested --input/--output handling, and the file opens. 4-space indented.

    `want_in`/`want_out` follow the object shape: a consumer has no output, a
    generator has no input.
    """
    decls = []
    clauses = []
    usage_parts = []
    required: list[str] = []  # gh-2557: flags the run must be given
    help_rows = []  # (flag display, help text) for the --help screen
    for f in flags:
        chs = f.get("choices")
        if chs:
            # choice flag: parse the string arg to its index via jm_parse_<name>
            didx = chs.index(f["default"]) if f.get("default") in chs else 0
            decls.append(f"    int {f['name']} = {didx};")
            # gh-2743: a required choice is refused when absent, as a
            # required number is (gh-2557) and as argparse refuses it.
            must = bool(f.get("required"))
            if must:
                decls.append(f"    int {f['name']}_given = 0;")
                required.append(f["name"])
            clauses.append(
                f'if (!strcmp(argv[i], "--{f["name"]}") && i + 1 < argc) {{\n'
                f"            {f['name']} = jm_parse_{f['name']}(argv[++i]);\n"
                f"            if ({f['name']} < 0) {{\n"
                f'                fprintf(stderr, "error: --{f["name"]} must'
                f' be one of: {" ".join(chs)}\\n");\n'
                f"                return 2;\n"
                f"            }}\n"
                + (f"            {f['name']}_given = 1;\n" if must else "")
                + "        }"
            )
            _use = f"--{f['name']} {'|'.join(chs)}"
            usage_parts.append(_use if must else f"[{_use}]")
            help_rows.append((f"--{f['name']} {'|'.join(chs)}", f["help"]))
            continue
        ct = f["type"]
        if ct not in _C_PARSE:
            continue  # not CLI-parseable; ctor uses its default literal
        # gh-2557: a ctor flag starts at the binding's own default, which
        # for a `default_raw` param is the raw expression.
        decls.append(
            f"    {ct} {f['name']} = {f.get('c_default') or f['default']};"
        )
        parse = cli_number_c(ct, f["name"], "argv[++i]")  # gh-2225
        # A required param has no default to start at: the run is refused
        # without it, after the loop, as argparse refuses it.
        must = bool(f.get("required"))
        if must:
            decls.append(f"    int {f['name']}_given = 0;")
            required.append(f["name"])
        clauses.append(
            f'if (!strcmp(argv[i], "--{f["name"]}") && i + 1 < argc) {{\n'
            f"            {f['name']} = {parse};\n"
            + (f"            {f['name']}_given = 1;\n" if must else "")
            + "        }"
        )
        usage_parts.append(
            f"--{f['name']} V" if must else f"[--{f['name']} V]"
        )
        help_rows.append((f"--{f['name']} V", f["help"]))

    if want_in:
        decls.append("    const char *in_path = NULL;")
        clauses.append(
            'if ((!strcmp(argv[i], "--input") || !strcmp(argv[i], "-i"))\n'
            "                   && i + 1 < argc) {\n"
            "            in_path = argv[++i];\n"
            "        }"
        )
        usage_parts.append("[--input FILE]")
        help_rows.append(("--input, -i FILE", "input file (default: stdin)"))
    if want_out:
        decls.append("    const char *out_path = NULL;")
        clauses.append(
            'if ((!strcmp(argv[i], "--output") || !strcmp(argv[i], "-o"))\n'
            "                   && i + 1 < argc) {\n"
            "            out_path = argv[++i];\n"
            "        }"
        )
        usage_parts.append("[--output FILE]")
        help_rows.append(
            ("--output, -o FILE", "output file (default: stdout)")
        )
    if want_record:
        decls.append("    const char *record_path = NULL;")
        clauses.append(
            'if (!strcmp(argv[i], "--record") && i + 1 < argc) {\n'
            "            record_path = argv[++i];\n"
            "        }"
        )
        usage_parts.append("[--record FILE]")
        help_rows.append(
            ("--record FILE", "write a JSON record of the resolved run")
        )

    usage = f"usage: {name} " + " ".join(usage_parts)
    # --help/-h: print usage + a per-flag description table, then exit 0.
    help_lines = [usage]
    for disp, htext in help_rows:
        if not htext:
            help_lines.append(f"  {disp}")
        elif len(disp) <= 24:
            help_lines.append(f"  {disp:<26}{htext}")
        else:
            help_lines.append(f"  {disp}  {htext}")
    help_body = "\\n".join(help_lines)
    if clauses:
        clauses.insert(
            0,
            'if (!strcmp(argv[i], "--help") || !strcmp(argv[i], "-h")) {\n'
            f'            fputs("{help_body}\\n", stdout);\n'
            "            return 0;\n"
            "        }",
        )
    if clauses:
        loop = (
            "    for (int i = 1; i < argc; i++) {\n"
            "        " + " else ".join(clauses) + " else {\n"
            f'            fprintf(stderr, "{usage}\\n");\n'
            "            return 2;\n"
            "        }\n"
            "    }"
        )
    else:
        loop = "    (void)argc;\n    (void)argv;"

    # Suppress unused-variable warnings for extra flags the generated loop
    # doesn't consume (non-ctor, non-"consumed" extras for custom logic).
    voids = [
        f"    (void){f['name']};"
        for f in flags
        if f["type"] in _C_PARSE and not f["ctor"] and not f.get("consumed")
    ]

    opens = []
    if want_in:
        opens.append('    FILE *in = in_path ? fopen(in_path, "rb") : stdin;')
    if want_out:
        opens.append(
            '    FILE *out = out_path ? fopen(out_path, "wb") : stdout;'
        )
    if opens:
        cond = (
            "!in || !out"
            if (want_in and want_out)
            else ("!in" if want_in else "!out")
        )
        # gh-944: close whichever stream DID open before bailing out. The
        # normal path already closes both (see the `tail` below); this branch
        # returned holding one of them, which is the only place
        # clang-analyzer-unix.Stream had to complain about. Guarded on
        # non-NULL and on not being the std stream, exactly as the tail is --
        # fclose(stdin) is not this program's to call.
        fails = []
        if want_in:
            fails.append("        if (in && in != stdin) fclose(in);")
        if want_out:
            fails.append("        if (out && out != stdout) fclose(out);")
        opens += [
            f"    if ({cond}) {{",
            '        fprintf(stderr, "error: cannot open input/output\\n");',
            *fails,
            "        return 1;",
            "    }",
        ]

    chunks = [*decls, "", loop]
    for r in required:
        chunks += [
            "",
            f"    if (!{r}_given) {{\n"
            f'        fprintf(stderr, "error: --{r} is required\\n'
            f'{usage}\\n");\n'
            "        return 2;\n"
            "    }",
        ]
    if voids:
        chunks += ["", *voids]
    if opens:
        chunks += ["", "\n".join(opens)]
    return "\n".join(chunks)


#: The targets an ``[[app]]`` row may name, one per face (module
#: docstring): what `jm app --target` accepts, and what the gh-2564 gate
#: renders, builds and runs every app source through.
TARGETS = ("c", "console", "pep723")

_APP_BLOCK = 4096

# ── output sample-type conversion (gh-184, Tier 2.2) ─────────────────────────
# For a complex-float (cf32) output stream, `jm app` offers a built-in
# `--sample_type` choice flag that converts each block to the chosen wire type
# on write. The choice index drives jm_convert_block directly (0=cf32 … 4=ci8),
# so no separate enum is needed; full-scale for the integer types is ±1.0.
_SAMPLE_TYPES = ["cf32", "cf64", "ci32", "ci16", "ci8"]

_SAMPLE_TYPE_C = """\
#include "<<inc_prefix>>clib_common.h"

/* Clamp v to [-1, 1] and scale to a signed integer of full-scale fs_val. */
static long
jm_q(float v, double fs_val)
{
    if (v > 1.0f) v = 1.0f;
    if (v < -1.0f) v = -1.0f;
    return (long)(v * fs_val);
}

/* Convert a cf32 block to the selected wire type into `bytes` (interleaved
   I/Q); returns bytes written.  0=cf32 1=cf64 2=ci32 3=ci16 4=ci8. */
static size_t
jm_convert_block(const float _Complex *in, size_t n, int st,
                 unsigned char *bytes)
{
    switch (st) {
    case 1: {
        double _Complex *o = (double _Complex *)bytes;
        for (size_t i = 0; i < n; i++)
            o[i] = (double)crealf(in[i]) + (double)cimagf(in[i]) * I;
        return n * sizeof(double _Complex);
    }
    case 2: {
        int32_t *o = (int32_t *)bytes;
        for (size_t i = 0; i < n; i++) {
            o[2 * i] = (int32_t)jm_q(crealf(in[i]), 2147483647.0);
            o[2 * i + 1] = (int32_t)jm_q(cimagf(in[i]), 2147483647.0);
        }
        return n * 2 * sizeof(int32_t);
    }
    case 3: {
        int16_t *o = (int16_t *)bytes;
        for (size_t i = 0; i < n; i++) {
            o[2 * i] = (int16_t)jm_q(crealf(in[i]), 32767.0);
            o[2 * i + 1] = (int16_t)jm_q(cimagf(in[i]), 32767.0);
        }
        return n * 2 * sizeof(int16_t);
    }
    case 4: {
        int8_t *o = (int8_t *)bytes;
        for (size_t i = 0; i < n; i++) {
            o[2 * i] = (int8_t)jm_q(crealf(in[i]), 127.0);
            o[2 * i + 1] = (int8_t)jm_q(cimagf(in[i]), 127.0);
        }
        return n * 2 * sizeof(int8_t);
    }
    default: /* 0 = cf32: raw passthrough */
        memcpy(bytes, in, n * sizeof(float _Complex));
        return n * sizeof(float _Complex);
    }
}
"""

# ── output container + byte order (gh-193, 0.17.0) ───────────────────────────
# `--file-type raw|csv` and `--endian le|be` ride on the same cf32 output stream
# as `--sample_type`. raw = interleaved I/Q (byte-swapped per element when big-
# endian); csv = one "I,Q" line per sample (text, endian-agnostic). The host is
# assumed little-endian (jm's targets), so big-endian output reverses each
# element on the way out.
_WRITE_BLOCK_C = """\
#include <math.h>

/* gh-2254: write v so it reads back exactly -- `digits` significant digits
   (the type's round-trip count), or, for a non-finite v, nan_s / inf_s with
   a '-' before a negative infinity. A NaN's sign is dropped, as Python's
   `%` drops it, where printf writes "-nan". The one writer of a real both
   the csv lines and the --record JSON go through, with their own spellings
   of the non-finite values. */
static void
jm_put_real(FILE *f, double v, int digits, const char *nan_s,
            const char *inf_s)
{
    if (isnan(v))
        fputs(nan_s, f);
    else if (isinf(v))
        fprintf(f, "%s%s", v < 0 ? "-" : "", inf_s);
    else
        fprintf(f, "%.*g", digits, v);
}

/* One csv I,Q line, each component as Python's `%.<digits>g` writes it. */
static void
jm_put_iq(FILE *f, double re, double im, int digits)
{
    jm_put_real(f, re, digits, "nan", "inf");
    fputc(',', f);
    jm_put_real(f, im, digits, "nan", "inf");
    fputc('\\n', f);
}

/* Bytes per I or Q element for sample type st (for big-endian swapping). */
static size_t
jm_elem_size(int st)
{
    switch (st) {
    case 1: return sizeof(double);
    case 2: return sizeof(int32_t);
    case 3: return sizeof(int16_t);
    case 4: return sizeof(int8_t);
    default: return sizeof(float);
    }
}

/* Write n cf32 samples in the chosen sample_type/endian/file_type.
   ftype: 0=raw 1=csv.  endian: 0=little 1=big (raw only). */
static void
jm_write_block(FILE *out, const float _Complex *in, size_t n, int st,
               int endian, int ftype, unsigned char *bytes)
{
    if (ftype == 1) { /* csv: one I,Q line per sample */
        for (size_t i = 0; i < n; i++) {
            float re = crealf(in[i]), im = cimagf(in[i]);
            if (st == 0)
                jm_put_iq(out, (double)re, (double)im, JM_CSV_CF32);
            else if (st == 1)
                jm_put_iq(out, (double)re, (double)im, JM_CSV_CF64);
            else {
                double sc = (st == 2) ? 2147483647.0
                            : (st == 3) ? 32767.0
                                        : 127.0;
                fprintf(out, "%ld,%ld\\n", jm_q(re, sc), jm_q(im, sc));
            }
        }
        return;
    }
    size_t nb = jm_convert_block(in, n, st, bytes);
    if (endian == 1) { /* big-endian: reverse each element's bytes */
        size_t es = jm_elem_size(st);
        if (es > 1)
            for (size_t off = 0; off + es <= nb; off += es)
                for (size_t a = 0, b = es - 1; a < b; a++, b--) {
                    unsigned char t = bytes[off + a];
                    bytes[off + a] = bytes[off + b];
                    bytes[off + b] = t;
                }
    }
    fwrite(bytes, 1, nb, out);
}
""".replace("JM_CSV_CF32", str(_real_digits("float"))).replace(
    "JM_CSV_CF64", str(_real_digits("double"))
)


def _is_recorded_real(f: dict) -> bool:
    return (
        not f.get("choices")
        and f["type"] in _C_PARSE
        and T._CTYPE_META[f["type"]]["kind"] == "float"
    )


def _c_choice_arrays(flags: list[dict]) -> str:
    """Static name tables for choice flags, so --record can print the chosen
    string (the parser stores the index)."""
    out = []
    for f in flags:
        chs = f.get("choices")
        if not chs:
            continue
        lit = ", ".join(f'"{c}"' for c in chs)
        out.append(
            f"static const char *const jm_choices_{f['name']}[] = {{{lit}}};"
        )
    return "\n".join(out)


def _c_record_block(flags: list[dict], name: str, version: str) -> str:
    """Emit a `--record` JSON dump of the resolved run from the parsed locals."""
    lines = [
        "    if (record_path) {",
        '        FILE *rec = fopen(record_path, "w");',
        "        if (rec) {",
        f'            fprintf(rec, "{{\\"tool\\":\\"{name}\\",'
        f'\\"version\\":\\"{version}\\"");',
    ]
    for f in flags:
        nm = f["name"]
        if f.get("choices"):
            lines.append(
                f'            fprintf(rec, ",\\"{nm}\\":\\"%s\\"", '
                f"jm_choices_{nm}[{nm}]);"
            )
        elif _is_recorded_real(f):
            # gh-2254: the digits `c_printf` writes this type with, through
            # the csv's writer (`_WRITE_BLOCK_C`, always beside a record).
            # JSON has no spelling for a non-finite number and `%g` writes
            # `inf` / `nan`, which no JSON reader takes: these are the ones
            # Python's `json` writes for the Python face's record and reads
            # back, and `strtod` reads them too, so either record replays.
            lines.append(f'            fprintf(rec, ",\\"{nm}\\":");')
            lines.append(
                f"            jm_put_real(rec, (double){nm}, "
                f'{_real_digits(f["type"])}, "NaN", "Infinity");'
            )
        elif f["type"] in _C_PARSE:
            fmt, cast = c_printf(f["type"])
            lines.append(
                f'            fprintf(rec, ",\\"{nm}\\":{fmt}", {cast}{nm});'
            )
    lines += [
        '            fprintf(rec, "}\\n");',
        "            fclose(rec);",
        "        }",
        "    }",
    ]
    return "\n".join(lines)


def _py_record_block(flags: list[dict], name: str, version: str) -> str:
    """Emit a `--record` JSON dump in Python from the parsed args."""
    fields = [f'"tool": "{name}"', f'"version": "{version}"']
    for f in flags:
        if f.get("choices") or f["type"] in _C_PARSE:
            fields.append(f'"{f["name"]}": args.{f["name"]}')
    # One key per line with a trailing comma: the layout ruff keeps at any
    # width, where the one-line dict ran past it (gh-1478).
    body = "".join(f"                    {fl},\n" for fl in fields)
    return (
        "    if args.record:\n"
        "        import json\n"
        "\n"
        '        with open(args.record, "w") as _rf:\n'
        "            json.dump(\n"
        "                {\n"
        f"{body}"
        "                },\n"
        "                _rf,\n"
        "                indent=2,\n"
        "            )"
    )


def _is_cf32_out(ret_t: str) -> bool:
    """True if the output element type is single-precision complex (cf32)."""
    elem = T.array_elem_ctype(ret_t).replace("complex", "_Complex")
    return " ".join(elem.split()) == "float _Complex"


def _c_choice_parsers(flags: list[dict]) -> str:
    """Generate a `jm_parse_<name>` string→index helper per choice flag."""
    out = []
    for f in flags:
        chs = f.get("choices")
        if not chs:
            continue
        body = "".join(
            f'    if (!strcmp(s, "{c}")) return {i};\n'
            for i, c in enumerate(chs)
        )
        out.append(
            f"static int\njm_parse_{f['name']}(const char *s)\n{{\n"
            f"{body}    return -1;\n}}"
        )
        if f.get("constants"):
            # gh-1450: the parser returns an INDEX; this is what create()
            # is handed for it (see `_ctor_c_args`).
            vals = ", ".join(f["constants"])
            out.append(
                f"static const int jm_values_{f['name']}[] = {{{vals}}};"
            )
    return "\n\n".join(out)


def _c_io_loop(
    shape: str,
    component: str,
    arg_t: str,
    ret_t: str,
    sample_type: bool = False,
    *,
    csym: str,
) -> str:
    """4-space-indented C body for the given object shape.

    When `sample_type` is set (a cf32 output stream with `--sample_type`), the
    block is converted to the chosen wire type via jm_convert_block before the
    write, sized for the widest type (cf64).
    """
    n = _APP_BLOCK
    if shape == "blockwise" and sample_type:
        ie = T.array_elem_ctype(arg_t)
        return (
            f"    {ie} inbuf[{n}];\n"
            f"    float _Complex outbuf[{n}];\n"
            f"    unsigned char jm_bytes[{n} * sizeof(double _Complex)];\n"
            f"    size_t k;\n"
            f"    while ((k = fread(inbuf, sizeof inbuf[0], {n}, in)) > 0) {{\n"
            f"        {csym}_steps(state, inbuf, k, outbuf);\n"
            f"        jm_write_block(out, outbuf, k, sample_type, endian,"
            f" file_type, jm_bytes);\n"
            f"    }}"
        )
    if shape == "generator" and sample_type:
        return (
            f"    float _Complex outbuf[{n}];\n"
            f"    unsigned char jm_bytes[{n} * sizeof(double _Complex)];\n"
            f"    size_t produced = 0;\n"
            f"    while (produced < count) {{\n"
            f"        size_t k = (count - produced) < {n}\n"
            f"                       ? (count - produced) : (size_t){n};\n"
            f"        {csym}_steps(state, outbuf, k);\n"
            f"        jm_write_block(out, outbuf, k, sample_type, endian,"
            f" file_type, jm_bytes);\n"
            f"        produced += k;\n"
            f"    }}"
        )
    if shape == "scalar":
        return (
            f"    {arg_t} x;\n"
            f"    while (fread(&x, sizeof x, 1, in) == 1) {{\n"
            f"        {ret_t} y = {csym}_step(state, x);\n"
            f"        fwrite(&y, sizeof y, 1, out);\n"
            f"    }}"
        )
    if shape == "blockwise":
        ie = T.array_elem_ctype(arg_t)
        oe = T.array_elem_ctype(ret_t)
        return (
            f"    {ie} inbuf[{n}];\n"
            f"    {oe} outbuf[{n}];\n"
            f"    size_t k;\n"
            f"    while ((k = fread(inbuf, sizeof inbuf[0], {n}, in)) > 0) {{\n"
            f"        {csym}_steps(state, inbuf, k, outbuf);\n"
            f"        fwrite(outbuf, sizeof outbuf[0], k, out);\n"
            f"    }}"
        )
    if shape == "consumer":
        return (
            f"    {arg_t} inbuf[{n}];\n"
            f"    size_t k;\n"
            f"    while ((k = fread(inbuf, sizeof inbuf[0], {n}, in)) > 0) {{\n"
            f"        {csym}_steps(state, inbuf, k);\n"
            f"    }}"
        )
    if shape == "generator":
        return (
            f"    {ret_t} outbuf[{n}];\n"
            f"    size_t produced = 0;\n"
            f"    while (produced < count) {{\n"
            f"        size_t k = (count - produced) < {n}\n"
            f"                       ? (count - produced) : (size_t){n};\n"
            f"        {csym}_steps(state, outbuf, k);\n"
            f"        fwrite(outbuf, sizeof outbuf[0], k, out);\n"
            f"        produced += k;\n"
            f"    }}"
        )
    return ""


# libm, by the one reference every generated link line uses: an absolute
# path from `find_library`, empty where there is no libm (Windows). It was
# `$<$<NOT:$<PLATFORM_ID:Windows>>:m>` here -- the bare name `m` inside a
# generator expression, which a target named `m` (`jm module m`, the
# extension) shadows exactly as gh-1305 measured: macOS refuses the MH_BUNDLE
# at link, Linux links the module DSO (gh-2556's gate, on macOS).
_LIBM = R.LIBM_REF


def _app_object_link(cfg: dict, object_: str) -> str:
    """Libraries an object app links: the object's own core, its `depends_on`
    cores, and libm (gh-187).

    OBJECT libraries don't propagate their PUBLIC link deps' objects to a
    consuming executable, so an object's `depends_on` cores must be named on the
    app's own link line — otherwise create()/step() reach undefined symbols
    (e.g. lo_create) at link time.
    """
    libs = [f"{object_}_core"]
    # gh-2954: the one reader -- a table entry is read, and a `test_only`
    # one is no part of an application.
    for core in dep_core_libs(C.depends_on_raw(cfg, object_)):
        if core not in libs:
            libs.append(core)
    return " ".join(libs) + " " + _LIBM


def _reserved_targets(cfg: dict, root: "Path | None" = None) -> frozenset:
    """CMake target names already claimed by the project.

    Delegates to :func:`_targets.claimed`, which answers both halves: what jm
    will emit for *cfg*, and what the project declares in its own root
    ``CMakeLists.txt``. This used to be the first half alone, hand-maintained
    here — so a `add_executable(myapp ...)` the project wrote was invisible and
    `jm app --name myapp` emitted a second target beside it, which CMake
    refuses to configure (gh-1046). The same list had also gone stale in its
    own half, omitting `bench_<comp>_core` while jm emitted it.
    """
    return _targets.claimed(cfg, root)


def _c_apps(cfg: dict) -> "list[dict]":
    """The ``[[app]]`` rows that build a C executable, in manifest order.

    A row whose source the manifest no longer declares is left out: it
    cannot link, and `apply` refuses it by name (:func:`_missing`).
    """
    return [
        e
        for e in C.apps(cfg)
        if e.get("target") == "c" and _missing(cfg, e) is None
    ]


def _exe_targets(cfg: dict, root: "Path | None" = None) -> "dict[str, str]":
    """A collision-free CMake target id for each C app, by app name.

    Normally the target id equals the app ``name`` (so ``cmake --build
    --target <name>`` is intuitive and the binary is ``<name>``).  When
    ``name`` collides with an existing target — e.g. ``jm app --name wfmgen``
    over a ``wfmgen`` module ext target — suffix the *target id* (``<name>_app``)
    while keeping the binary name ``<name>`` via ``OUTPUT_NAME`` (gh-184).

    Detection runs on the user-facing ``name`` (not a prior suffixed id), so
    re-running ``jm apply`` yields the same id — never ``<name>_app_app``.
    gh-2074: a suffixed id also avoids every other C app's name, so ``x``
    (taken by a module) and an app named ``x_app`` never both claim
    ``x_app``, in whichever order the manifest lists them."""
    reserved = _reserved_targets(cfg, root)
    names = [e["name"] for e in _c_apps(cfg)]
    out: "dict[str, str]" = {}
    for name in names:
        target = name
        if name in reserved:
            target = f"{name}_app"
            while target in reserved or target in names:
                target += "_app"
        out[name] = target
    return out


def _cmake_app_block(cfg: dict, root: "Path | None" = None) -> str:
    """jm's App block in the root ``CMakeLists.txt``: one executable per C
    app the manifest declares (gh-2074), or ``""`` when it declares none.

    One block for every C app rather than one per app, so the region jm owns
    there is a function of the manifest alone: a second app adds its lines
    to it, and `jm remove app` takes them out, without either reading what an
    earlier run wrote.
    """
    targets = _exe_targets(cfg, root)
    parts = []
    for entry in _c_apps(cfg):
        name = entry["name"]
        tgt = targets[name]
        # When the target id differs from the app name (collision
        # avoidance), keep the built binary named <name> via OUTPUT_NAME.
        output_name_line = (
            f"set_target_properties({tgt} PROPERTIES OUTPUT_NAME {name})\n"
            if tgt != name
            else ""
        )
        parts.append(
            f"add_executable({tgt} {INC.APP_DIR}/{name}.c)\n"
            f"{output_name_line}"
            f"target_link_libraries({tgt} PRIVATE "
            f"{_link_target(cfg, entry)})\n"
            f"install(TARGETS {tgt} DESTINATION bin)\n"
        )
    if not parts:
        return ""
    return (
        f"{_APP_CMAKE_SENTINEL}"
        "─────────────────────────────────────────────────────────\n"
        + "\n".join(parts)
        + f"{_APP_CMAKE_END}"
        "─────────────────────────────────────────────────────────\n"
    )


def _splice_cmake(cmake: Path, cfg: dict, root: Path) -> bool:
    """Write the App block for *cfg*'s C apps into *cmake*; True if changed.

    Inserted at the end, after a blank line, the first time; replaced in
    place after that; and taken out with that blank line when the manifest
    holds no C app any more, so the file is the one no app ever touched.
    """
    old = cmake.read_text(encoding="utf-8")
    block = _cmake_app_block(cfg, root)
    start = old.find(_APP_CMAKE_SENTINEL)
    end = old.find(_APP_CMAKE_END)
    if start != -1 and end != -1:
        end = old.index("\n", end) + 1
        head = old[:start]
        if not block and head.endswith("\n\n"):
            head = head[:-1]
        text = head + block + old[end:]
    elif block:
        text = old if old.endswith("\n") else old + "\n"
        text += "\n" + block
    else:
        return False
    if text == old:
        return False
    # gh-2906: a root CMakeLists `status_allow` names is the author's.
    if not C.may_write_module_file(cfg, None, root, cmake):
        from ._object import kept

        kept(cmake)
        return False
    _textio.write_text(cmake, text)
    return True


def _update_pyproject_scripts(root: Path, name: str, dotted: str) -> bool:
    """Add/update [project.scripts] in pyproject.toml using tomlkit.

    *dotted* is the console module's import path, which the caller derived
    from where it wrote ``cli.py`` -- one derivation, so the entry point
    cannot name a module the scaffold did not write.

    Returns True on success, False if tomlkit is absent or pyproject.toml
    does not exist (caller should print manual instructions instead)."""
    pyproject = root / "pyproject.toml"
    if not LK.exists(
        pyproject,
        LK.absent(
            "whether a path _update_pyproject_scripts writes or reads is there"
        ),
    ):
        return False
    try:
        import tomlkit as _tk
    except ModuleNotFoundError:
        return False

    doc = _tk.loads(pyproject.read_text(encoding="utf-8"))
    if "project" not in doc:
        doc.add("project", _tk.table())
    if "scripts" not in doc["project"]:
        doc["project"].add("scripts", _tk.table())
    doc["project"]["scripts"][name] = f"{dotted}:main"
    _textio.write_text(pyproject, _tk.dumps(doc))
    return True


def _is_scalar(t: str) -> bool:
    return t in T._CTYPE_META and t != "const char *"


def _is_scalar_array(t: str) -> bool:
    if not T.is_array_param_type(t):
        return False
    return _is_scalar(T.array_elem_ctype(t))


def _app_shape(cfg: dict, component: str) -> str | None:
    """Classify the object's I/O shape so the right parser + loop can be
    generated: 'scalar', 'blockwise', 'consumer', 'generator', or None (an
    unsupported shape that falls back to an <<IMPLEMENT>> stub)."""
    if C.is_no_step(cfg, component):
        return None
    arg_t = C.arg_type(cfg, component)
    ret_t = C.return_type(cfg, component)
    if _is_scalar(arg_t) and _is_scalar(ret_t):
        return "scalar"
    if _is_scalar_array(arg_t) and _is_scalar_array(ret_t):
        return "blockwise"
    if _is_scalar(arg_t) and ret_t == "void":
        return "consumer"
    if arg_t == "void" and _is_scalar(ret_t):
        return "generator"
    return None


# ── module-function apps ─────────────────────────────────────────────────────
def _find_fn(cfg: dict, function: str, module: str | None):
    """Return (module, fn_dict) for the named function, or (None, None)."""
    mods = [module] if module else C.modules(cfg)
    for m in mods:
        for fn in C.module_functions(cfg, m):
            if fn["name"] == function:
                return m, fn
    return None, None


def _fn_generatable(fn: dict) -> bool:
    """A function app is generatable when every param is a CLI-parseable scalar
    and the return is a scalar (or void)."""
    for p in fn.get("params", []):
        # gh-2683: a scalar out param is a pointer the app has no flag for.
        if p["type"] not in _C_PARSE or T.param_writable(p):
            return False
    ret = fn.get("return_type", "void")
    return ret == "void" or ret in _C_PARSE


def _fn_flags(params: list[dict]) -> list[dict]:
    """A function app's flags, one per parameter, through the one flag
    model (gh-2560): a defaulted parameter (gh-240) starts at its default
    on both faces, and the rest are required on both."""
    return [
        {
            **_value_flag(
                p["name"],
                p["type"],
                p.get("default", ""),
                required=not p.get("default"),
                ctor=False,
            ),
            "help": p["name"],
            "consumed": True,
        }
        for p in params
    ]


def _c_call_print(function: str, ret_t: str, param_names: list[str]) -> str:
    args = ", ".join(param_names)
    if ret_t == "void" or ret_t not in _C_PARSE:
        return f"    {function}({args});"
    # gh-2254: a real round-trips exactly, as the Python face's print()
    # does -- the same value, though not always the same text.
    fmt, cast = c_printf(ret_t)
    return (
        f"    {ret_t} result = {function}({args});\n"
        f'    printf("{fmt}\\n", {cast}result);'
    )


def _build_fn_ctx(
    cfg: dict, module: str, function: str, name: str, fn: dict
) -> dict[str, str]:
    pkg = C.project_name(cfg)
    params = fn.get("params", [])
    ret_t = fn.get("return_type", "void")
    fn_flags = _fn_flags(params)
    pnames = [p["name"] for p in params]
    arg_parse_block = _c_argv_parser(
        name, fn_flags, want_in=False, want_out=False
    )
    return {
        "name": name,
        "project": pkg,
        "package": pkg,
        "version": C.project_version(cfg),
        "module": module,
        # gh-2427: the module core's header, where the layout puts it.
        "core_include": INC.core_include(C.module_paths(module).cname, cfg),
        "function": function,
        "argparse_state_args": _argparse_block(fn_flags),
        "arg_parse_block": arg_parse_block,
        # gh-2225: the checked number parsers its flags call.
        "helpers": _c_default_headers(
            fn_flags, cli_number_helpers(arg_parse_block)
        ),
        # gh-1591: the C call names the function's SYMBOL stem (`<p>_<fn>`
        # under a c_prefix); `function` above stays the Python name.
        # gh-1706: a `why = true` function takes a trailing
        # `const char **why` that is not a manifest param; NULL is "no
        # reason wanted", so the call still matches the prototype.
        "call_and_print": _c_call_print(
            CSYM.stem(cfg, function),
            ret_t,
            pnames + (["NULL"] if truthy(fn.get("why")) else []),
        ),
        "py_call": _py_call(
            f"    result = {function}(", fn_flags, keyword=False
        ),
        # gh-2063: each face's import of the function, from where the
        # package re-exports it, as an object app's import of its class.
        **_imports(cfg, module, function),
        "description_arg": str_kwarg_lines(
            "        ",
            "description",
            f"{pkg}: {function}() command-line tool.",
        ),
    }


def _imports(cfg: dict, module: "str | None", name: str) -> "dict[str, str]":
    """Each Python face's import of *name*, the class or function its app
    calls, from *module* (None for a standalone object).

    gh-2063: both read the one answer to "which package re-exports it",
    `_config.module_package_resolved` (gh-2054). That package's
    ``__init__.py`` is what imports *name* from the extension, and it is
    where a console app's ``cli.py`` is written (:func:`_console_module`),
    so the console face imports from its own package, ``from . import``;
    the PEP 723 script, outside the package, by the absolute path
    `_docstring.class_import_path` spells. Each is held to 79 columns by
    the rule every import jm writes follows (gh-2514). A function app
    spelled its module id instead: ``from .dsp.filters import`` inside
    ``dsp/filters/``, and the id's path where the module declares
    ``package``.

    >>> cfg = {"project": {"name": "p"},
    ...        "module": {"m": {"package": "other"}}}
    >>> sorted(_imports(cfg, "m", "fx").values())
    ['from . import fx', 'from p.other import fx']
    """
    path = class_import_path(
        C.project_name(cfg), C.module_package_resolved(cfg, module or "")
    )
    return {
        "import_console": _fmt_from_import("", [name], marker=""),
        "import_pep723": R.class_import(path, name),
    }


# ── subcommand apps ──────────────────────────────────────────────────────────
def _cmd_flag_dicts(flags: list[dict]) -> list[dict]:
    out = []
    for f in flags:
        t = f["type"]
        out.append(
            {
                "name": f["name"],
                "type": t,
                "default": f.get("default")
                or T._CTYPE_META.get(t, {}).get("zero", "0"),
                "help": f.get("help", ""),
                "ctor": False,
            }
        )
    return out


def _c_command_handlers(commands: list[dict]) -> str:
    parts = []
    for c in commands:
        flags = _cmd_flag_dicts(c.get("flags", []))
        parse = _c_argv_parser(c["name"], flags, want_in=False, want_out=False)
        parts.append(
            f"static int\ncmd_{c['name']}(int argc, char *argv[])\n{{\n"
            f"{parse}\n"
            f"    /* <<IMPLEMENT: {c['name']}>> */\n"
            f"    return 0;\n}}"
        )
    return "\n\n".join(parts)


def _c_dispatch(commands: list[dict]) -> str:
    return "\n".join(
        f'    if (!strcmp(argv[1], "{c["name"]}")) {{\n'
        f"        return cmd_{c['name']}(argc - 1, argv + 1);\n"
        f"    }}"
        for c in commands
    )


def _cmd_usage(name: str, commands: list[dict]) -> str:
    names = ", ".join(c["name"] for c in commands)
    return f"usage: {name} <command> [options]  (commands: {names})"


def _py_command_fns(commands: list[dict]) -> str:
    """Each command's ``_cmd_<name>`` stub, two blank lines apart: the
    layout ``ruff format`` keeps between top-level functions (gh-2577)."""
    return "\n\n\n".join(
        f"def _cmd_{c['name']}(args: argparse.Namespace) -> None:\n"
        f"    # <<IMPLEMENT: {c['name']}>>\n"
        f"    _ = args"
        for c in commands
    )


def _py_subparsers(commands: list[dict]) -> str:
    lines = []
    for c in commands:
        var = f"p_{c['name']}"
        lines.append(
            f'    {var} = sub.add_parser("{c["name"]}", '
            f'help="{c.get("help", "")}")'
        )
        for f in _cmd_flag_dicts(c.get("flags", [])):
            pytype = _PYTYPE.get(f["type"], "str")
            pydef = (
                _py_default(f["default"], f["type"]) if f["default"] else None
            )
            if pydef is None:
                dr = "None"
            elif pytype in ("float", "int", "complex"):
                dr = pydef
            else:
                dr = _pystr(pydef)
            lines.append(
                f"    {var}.add_argument(\n"
                f'        "--{f["name"]}",\n'
                f"        type={pytype},\n"
                f"        default={dr},\n"
                f'        help="{f["help"] or f["name"]}",\n'
                f"    )"
            )
        lines.append(f"    {var}.set_defaults(_fn=_cmd_{c['name']})")
    return "\n".join(lines)


def _build_cmd_ctx(
    cfg: dict, name: str, commands: list[dict]
) -> dict[str, str]:
    pkg = C.project_name(cfg)
    handlers = _c_command_handlers(commands)
    return {
        "name": name,
        "project": pkg,
        "package": pkg,
        "version": C.project_version(cfg),
        # gh-2225: one copy of each checked number parser, for every
        # command's flags -- they share this translation unit.
        "helpers": cli_number_helpers(handlers),
        "command_handlers": handlers,
        "dispatch": _c_dispatch(commands),
        "usage": _cmd_usage(name, commands),
        "command_fns": _py_command_fns(commands),
        "subparsers": _py_subparsers(commands),
        "description_arg": str_kwarg_lines(
            "        ", "description", f"{pkg} command-line tool."
        ),
    }


def _build_ctx(
    cfg: dict,
    component: str,
    name: str,
    target: str,
    flags: list[dict] | None = None,
    argc_argv: bool = False,
    module: str | None = None,
) -> dict[str, str]:
    pkg = C.project_name(cfg)
    version = C.project_version(cfg)
    # gh-2063: the class the package re-exports -- its `class_name` when it
    # declares one -- not the title-cased component.
    Component = C.resolved_class_name(cfg, component)

    all_flags = _ctor_flags(cfg, component) + _extra_flags(flags)
    arg_t = C.arg_type(cfg, component)
    ret_t = C.return_type(cfg, component)

    # gh-1328: the app calls the constructor the manifest declares, not
    # `<comp>_create`. A `create_fn` project's app linked against a symbol
    # the tree does not define -- the same root as the scaffold that would
    # not compile, reached through a third face.
    create_name = C.object_create_name(cfg, component)
    csym = CSYM.stem(cfg, component)

    # gh-2552: a constructor declared `create_why` takes a trailing
    # `const char **why`: the app passes `WHY_C_ARG` and prints the sentence
    # the constructor wrote, or its own message when it wrote none.
    _cw = C.object_create_why(cfg, component)
    _why = [WHY_C_ARG] if _cw else []
    _failed = f"{create_name}() failed"
    app_create_fail = (
        f'        fprintf(stderr, "error: %s\\n",\n'
        f'                {WHY_LOCAL} ? {WHY_LOCAL} : "{_failed}");'
        if _cw
        else f'        fprintf(stderr, "error: {_failed}\\n");'
    )

    # gh-2564: create()'s parameters, from the one list its smoke test is
    # built from.
    from ._glue import component_ctx

    seeds = component_ctx(cfg, component, pkg)["c_create_seeds"]

    def _create_call(parsed: bool) -> str:
        a = ", ".join(
            [x for x in (_ctor_c_args(all_flags, parsed, seeds),) if x] + _why
        )
        return f"{create_name}({a})" if a else f"{create_name}()"

    shape = _app_shape(cfg, component)
    if shape is not None:
        # A generator produces N samples from internal state with no input,
        # driven by a synthetic --count flag; a consumer has no output.
        want_in = shape != "generator"
        want_out = shape != "consumer"
        parse_flags = list(all_flags)
        if shape == "generator":
            parse_flags.append(
                {
                    "name": "count",
                    "type": "size_t",
                    "default": "1024",
                    "help": "number of samples to generate",
                    "ctor": False,
                    "consumed": True,
                }
            )
        argparse_flags = list(parse_flags)
        # gh-184 Tier 2.2: a cf32 output stream gets a built-in --sample_type
        # choice flag + convert-on-write, in every face.
        sample_type = _is_cf32_out(ret_t) and shape in (
            "generator",
            "blockwise",
        )
        if sample_type:
            st_flag = {
                "name": "sample_type",
                "type": "choice",
                "default": "cf32",
                "choices": _SAMPLE_TYPES,
                "help": "output wire sample type",
                "ctor": False,
                "consumed": True,
            }
            # gh-193 (0.17.0): output container + byte order, on the same stream.
            ft_flag = {
                "name": "file_type",
                "type": "choice",
                "default": "raw",
                "choices": ["raw", "csv"],
                "help": "output container",
                "ctor": False,
                "consumed": True,
            }
            en_flag = {
                "name": "endian",
                "type": "choice",
                "default": "le",
                "choices": ["le", "be"],
                "help": "byte order (raw only)",
                "ctor": False,
                "consumed": True,
            }
            for fl in (st_flag, ft_flag, en_flag):
                parse_flags.append(fl)
                argparse_flags.append(fl)
            # --record is a path flag: parsed in C via want_record, surfaced in
            # Python argparse here (str/default None, not CLI-numeric/choice).
            argparse_flags.append(
                {
                    "name": "record",
                    "type": "const char *",
                    "default": "",
                    "help": "write a JSON record of the resolved run",
                    "ctor": False,
                }
            )
        arg_parse_block = _c_argv_parser(
            name,
            parse_flags,
            want_in=want_in,
            want_out=want_out,
            want_record=sample_type,
        )
        create_call = _create_call(parsed=True)
        io_loop = _c_io_loop(
            shape,
            component,
            arg_t,
            ret_t,
            sample_type=sample_type,
            csym=csym,
        )
        # gh-2225: the checked number parsers this block's flags call.
        helpers = "\n\n".join(
            x
            for x in (
                cli_number_helpers(arg_parse_block),
                _c_choice_parsers(parse_flags),
            )
            if x
        )
        if sample_type:
            helpers = "\n\n".join(
                x
                for x in (
                    helpers,
                    _c_choice_arrays(parse_flags),
                    _SAMPLE_TYPE_C + _WRITE_BLOCK_C,
                )
                if x
            )
            io_loop = (
                _c_record_block(parse_flags, name, version) + "\n\n" + io_loop
            )
        py_io_loop = R.render(
            _py_io_loop(
                shape,
                component,
                Component,
                arg_t,
                ret_t,
                sample_type=sample_type,
            ),
            {"py_create": _py_create(Component, all_flags)},
        )
        if sample_type:
            py_io_loop = (
                _py_record_block(parse_flags, name, version)
                + "\n"
                + py_io_loop
            )
        tail = []
        if want_in:
            tail.append("    if (in != stdin) fclose(in);")
        if want_out:
            tail.append("    if (out != stdout) fclose(out);")
        cleanup_tail = "\n".join(tail)
    else:
        # Fall back to a stub for shapes we don't generate a loop for. The
        # --argc-argv opt-in still controls whether an argv-parsing skeleton or
        # a plain (void) suppression is emitted here.
        argparse_flags = all_flags
        arg_parse_block = (
            "    if (argc > 1) {\n"
            "        /* <<IMPLEMENT: parse argv>> */\n"
            "    }"
            if argc_argv
            else "    (void)argc;\n    (void)argv;"
        )
        create_call = _create_call(parsed=False)
        io_loop = (
            "    /* <<IMPLEMENT: read stdin, call step()/steps(), "
            "write stdout>> */"
        )
        py_io_loop = R.render(
            "<<py_create>>\n"
            "    # <<IMPLEMENT: open input/output, call obj.step(), write>>\n"
            "    _ = obj\n"
            "    sys.exit(0)",
            {"py_create": _py_create(Component, all_flags)},
        )
        cleanup_tail = ""
        helpers = ""

    return {
        "name": name,
        "project": pkg,
        "package": pkg,
        # gh-2514: the parser's description, held to 79 columns where it
        # is made; gh-2063: each face's import of the class.
        **_imports(cfg, module, Component),
        "description_arg": str_kwarg_lines(
            "        ",
            "description",
            f"{pkg}: {Component}-powered stream tool.",
        ),
        "version": version,
        "component": component,
        "Component": Component,
        **CSYM.slots(cfg, component),
        # gh-2427: the component's header, where the layout puts it.
        "core_include": INC.core_include(component, cfg),
        "argparse_state_args": _argparse_block(argparse_flags),
        "py_io_loop": py_io_loop,
        "arg_parse_block": arg_parse_block,
        "io_loop": io_loop,
        "helpers": _c_default_headers(all_flags, helpers),
        "app_create_line": (
            (f"    {WHY_DECL}\n" if _cw else "")
            + f"    {csym}_state_t *state = {create_call};"
        ),
        "app_create_fail": app_create_fail,
        "create_name": create_name,
        "cleanup_tail": cleanup_tail,
        # gh-944: the same closes, one block deeper, for the `create() failed`
        # early return. Derived from cleanup_tail rather than written twice --
        # the two ran out of step once already, which is how a bail-out that
        # held both streams open shipped in the first place.
        "cleanup_tail_deep": "\n".join(
            "    " + ln if ln.strip() else ln
            for ln in cleanup_tail.splitlines()
        ),
    }


def _object_of(cfg: dict, entry: dict) -> str:
    """The object *entry*'s app is built from: its ``object``, or the first
    component when a hand-written row names none (as `jm app` does)."""
    return entry.get("object") or C.components(cfg)[0]


def _entry_module(cfg: dict, entry: dict) -> "str | None":
    """The module holding what *entry*'s app calls, or None.

    gh-1902, gh-2578: read off the manifest, never off the row's
    ``module`` alone. An object belongs to at most one module, and
    `_config.module_of` is the one reverse lookup; a function is found
    by :func:`_find_fn`, which searches every module when the row names
    none. Every face that names the module reads this: each Python face's
    import (:func:`_imports`), and where a console app's ``cli.py`` goes
    (:func:`_console_module`). Without it a module object's app run with
    no ``--module`` imported its class from the package root, which does
    not re-export it. A multi-command app calls nothing, so it has none.

    >>> cfg = {"module": {"m": {"objects": ["fir"]}}, "fir": {}}
    >>> _entry_module(cfg, {"target": "c", "name": "t", "object": "fir"})
    'm'
    """
    if entry.get("function") is not None:
        return _find_fn(cfg, entry["function"], entry.get("module") or None)[0]
    if entry.get("commands"):
        return None
    return C.module_of(cfg, _object_of(cfg, entry)) or None


def _missing(cfg: dict, entry: dict) -> "str | None":
    """Why *entry*'s app cannot be rendered from *cfg*, or None if it can.

    The one check, read by `jm app` before it writes, by `apply`'s replay,
    which refuses with it, and by `jm remove app`, which cannot tell an
    edited file from jm's when there is no render to compare it with.

    Examples
    --------
    >>> cfg = {"project": {"name": "p"}, "o": {}}
    >>> _missing(cfg, {"target": "c", "name": "p", "object": "o"}) is None
    True
    >>> _missing(cfg, {"target": "c", "name": "p", "object": "q"})
    "object 'q' not found."
    """
    function_ = entry.get("function")
    if function_ is not None:
        module = entry.get("module") or None
        _mod, fn = _find_fn(cfg, function_, module)
        if fn is None:
            where = f" in module '{module}'" if module else ""
            return f"function '{function_}' not found{where}."
        if not _fn_generatable(fn):
            return (
                f"function '{function_}' has non-scalar params or return; "
                "`jm app --function` supports scalar signatures only."
            )
        return None
    if entry.get("commands"):
        return None
    object_ = entry.get("object")
    if object_ is None and not C.components(cfg):
        return "no components found — run 'just-makeit object' first."
    if object_ is not None and object_ not in C.components(cfg):
        return _not_an_object(cfg, object_)
    obj = _object_of(cfg, entry)
    # gh-1902: a `--module` naming another module than the object's is a
    # claim the manifest contradicts, and the import it asked for names a
    # package that does not re-export the class.
    declared, owner = entry.get("module") or None, _entry_module(cfg, entry)
    if declared is not None and declared != owner:
        where = f"module '{owner}'" if owner else "no module"
        return (
            f"object '{obj}' is in {where}, not module '{declared}';"
            " drop `--module`: jm reads the object's module from the"
            " manifest."
        )
    # gh-2564: a constructor parameter no flag can supply and the binding
    # cannot do without.
    unflagged = _unflagged_required(cfg, obj)
    if unflagged:
        names = ", ".join(f"'{n}'" for n in unflagged)
        return (
            f"object '{obj}' requires constructor parameter(s) {names},"
            " which have no command-line form (an array, a path, a byte"
            " buffer or a handle), and the app is regenerated whole, so"
            " nothing written into it could supply them."
            + _omittable_advice(cfg, obj, unflagged)
        )
    return None


def _omittable_advice(cfg: dict, component: str, names: "list[str]") -> str:
    """Which of *names* ``default = "[]"`` would make omittable, if any.

    gh-2945: a refusal names a remedy only where jm accepts it. A path, a
    byte buffer and a handle take no default, nor does an ``--array-arg``
    (it is not an init-param row), nor a dtype-dispatched array
    (``real_type`` / ``real_create_fn``), so none of those is offered one.

    >>> cfg = {"o": {"init_params": [
    ...     {"name": "taps", "type": "float[]"},
    ...     {"name": "p", "type": "path"}]}}
    >>> _omittable_advice(cfg, "o", ["taps", "p"])
    ' Declare \\'taps\\' `default = "[]"` to make it omittable.'
    >>> _omittable_advice(cfg, "o", ["p"])
    ''
    """
    takes = [
        f"'{p[0]}'"
        for p in C.init_params(cfg, component)
        if p[0] in names
        and T.is_array_param_type(p[1])
        and not (p[4] and p[5])
    ]
    if not takes:
        return ""
    them = "it" if len(takes) == 1 else "them"
    return (
        f' Declare {", ".join(takes)} `default = "[]"` to make {them}'
        " omittable."
    )


def _not_an_object(cfg: dict, name: str) -> str:
    """Why `jm app --object` *name* has no app, *name* not being an object.

    A view (gh-504) is a second class over its parent's C core, not an
    object: it has no state or step of its own for an app to drive, and
    `jm app` wraps an object or a function. So naming one -- by its class
    or its lower-cased name, either of which an author may reach for -- is
    answered with what it is and the object to name instead, rather than
    a bare "not found" (gh-2564).

    >>> cfg = {"module": {"f": {"objects": ["bq"]}},
    ...        "bq": {"views": [{"class_name": "Peek"}]}}
    >>> print(_not_an_object(cfg, "Peek"))  # doctest: +ELLIPSIS
    'Peek' is a view of object 'bq' in module 'f', not an object: ...
    >>> _not_an_object(cfg, "ghost")
    "object 'ghost' not found."
    """
    for parent in C.components(cfg):
        for view in C.views(cfg, parent):
            cls = view.get("class_name", "")
            if name not in (cls, cls.lower()):
                continue
            return (
                f"'{name}' is a view of object '{parent}' in module"
                f" '{C.view_module(cfg, parent, view)}', not an object:"
                " `jm app` wraps an object or a function. Name the parent"
                f" (`--object {parent}`), or write a script over {cls} by"
                " hand."
            )
    return f"object '{name}' not found."


def _exit_if_missing(cfg: dict, entry: dict) -> None:
    """Exit 1 naming why *entry*'s app cannot be rendered
    (:func:`_missing`), if it cannot."""
    why = _missing(cfg, entry)
    if why is not None:
        print(f"error: {why}", file=sys.stderr)
        sys.exit(1)


def _link_target(cfg: dict, entry: dict) -> str:
    """What *entry*'s C executable links (gh-187)."""
    if entry.get("function") is not None:
        mod, _fn = _find_fn(
            cfg, entry["function"], entry.get("module") or None
        )
        # The module's core target is named for its cname (`dsp_filters`),
        # never the dotted id.
        return f"{C.module_paths(mod).cname}_core " + _LIBM
    if entry.get("commands"):
        # Stub command bodies link the project's aggregate static lib so any
        # component/function symbol is reachable once the user fills them in.
        return f"{C.project_name(cfg).replace('-', '_')}_lib_static"
    return _app_object_link(cfg, _object_of(cfg, entry))


def _plan(
    root: Path, cfg: dict, entry: dict, argc_argv: bool = False
) -> "tuple[dict, tuple[str, str, str]]":
    """The render context for *entry*'s app, and its three faces'
    templates (C, console, PEP 723). Exits naming what is missing when the
    manifest no longer declares the app's source (:func:`_missing`).

    *root* is the project: the PEP 723 face declares the project's own
    ``requires-python``, read from its ``pyproject.toml`` (gh-2631).
    """
    _exit_if_missing(cfg, entry)
    name = entry["name"]
    if entry.get("function") is not None:
        # ── module-function app ──────────────────────────────────────────
        mod, fn = _find_fn(cfg, entry["function"], entry.get("module") or None)
        ctx = _build_fn_ctx(cfg, mod, entry["function"], name, fn)
        tmpls = (R.APP_MAIN_FN_C, R.APP_CONSOLE_CLI_FN, R.APP_PEP723_FN)
    elif entry.get("commands"):
        # ── multi-command app ────────────────────────────────────────────
        ctx = _build_cmd_ctx(cfg, name, entry["commands"])
        tmpls = (R.APP_MAIN_CMD_C, R.APP_CONSOLE_CLI_CMD, R.APP_PEP723_CMD)
    else:
        # ── object app ───────────────────────────────────────────────────
        ctx = _build_ctx(
            cfg,
            _object_of(cfg, entry),
            name,
            entry["target"],
            flags=entry.get("flags", []),
            argc_argv=argc_argv,
            module=_entry_module(cfg, entry),
        )
        tmpls = (R.APP_MAIN_C, R.APP_CONSOLE_CLI, R.APP_PEP723)
    return {**ctx, "requires_python": _pythons.requires_python(root)}, tmpls


def _console_module(root: Path, cfg: dict, entry: dict) -> "tuple[Path, str]":
    """Where a console app's ``cli.py`` goes, and its import path.

    gh-187: scoped under the owning subpackage when the app is built from a
    module object or function, so it never collides with a
    ``src/<pkg>/cli.py`` already used by a ``cli`` subpackage. gh-2054: that
    subpackage is `_config.module_package_resolved`'s answer -- the package
    that re-exports the class the template's ``from . import`` names. One
    derivation for both, so the entry point cannot name a module the
    scaffold did not write.
    """
    pkg = C.project_name(cfg)
    module_dir = C.module_package_resolved(
        cfg, _entry_module(cfg, entry) or ""
    )
    cli_dir = root / "src" / pkg
    for part in module_dir.split("/"):
        if part:
            cli_dir = cli_dir / part
    return cli_dir / "cli.py", f"{class_import_path(pkg, module_dir)}.cli"


def _app_file(root: Path, cfg: dict, entry: dict) -> Path:
    """The one file *entry*'s app is: ``native/src/app/<name>.c``, its
    package's ``cli.py``, or ``<name>.py`` beside the manifest."""
    if entry["target"] == "c":
        return INC.app_path(root) / f"{entry['name']}.c"
    if entry["target"] == "console":
        return _console_module(root, cfg, entry)[0]
    return root / f"{entry['name']}.py"


def _main_file(
    root: Path, cfg: dict, entry: dict, argc_argv: bool = False
) -> "tuple[Path, str]":
    """The file *entry*'s app is, and the text jm renders into it.

    One render, read by the writer and by `jm remove app`, which keeps a
    file whose bytes are not this (:func:`remove`).
    """
    ctx, (c_tmpl, console_tmpl, pep_tmpl) = _plan(root, cfg, entry, argc_argv)
    if entry["target"] == "c":
        # gh-1583: the app includes the project's headers, in its layout.
        text = R.render(c_tmpl, {**INC.ctx_slots(root), **ctx})
    else:
        tmpl = console_tmpl if entry["target"] == "console" else pep_tmpl
        text = _wrap_summary(R.render(tmpl, ctx))
    return _app_file(root, cfg, entry), text


def _wrap_summary(text: str) -> str:
    """*text* with its module docstring's summary held to 79 columns.

    Every Python app face opens its docstring with a summary naming the
    project, the app and its class or function (gh-2514), so a long one
    passed 79 columns. That one line -- the first to open a docstring -- is
    wrapped by :func:`_pyfmt.reflow_docstring_open`; nothing else is read.

    >>> q = chr(34) * 3
    >>> out = _wrap_summary(q + "p: " + "word " * 16 + "end." + chr(10) + q)
    >>> [len(ln) <= 79 for ln in out.splitlines()]
    [True, True, True]
    >>> out.startswith(q + "p: word")
    True
    """
    from ._pyfmt import reflow_docstring_open

    lines = text.split("\n")
    at = next(i for i, ln in enumerate(lines) if ln.startswith(TRIPLE_QUOTE))
    lines[at : at + 1] = reflow_docstring_open(lines[at])
    return "\n".join(lines)


def _scaffold(
    root: Path, cfg: dict, entry: dict, argc_argv: bool = False
) -> "list[Path]":
    """Write *entry*'s app, and the wiring its target needs.

    Returns every path written, whether or not its bytes changed (see
    :func:`run`).
    """
    path, text = _main_file(root, cfg, entry, argc_argv)
    if entry["target"] == "c":
        return _run_c(root, cfg, entry, path, text)
    if entry["target"] == "console":
        return _run_console(root, cfg, entry, path, text)
    return _run_pep723(path, text)


def _declare(
    cfg: dict,
    target: str,
    name: "str | None",
    object_: "str | None",
    function_: "str | None",
    module: "str | None",
    flags: "list[dict] | None",
    commands: "list[dict] | None",
) -> dict:
    """The ``[[app]]`` row `jm app` appends for its flags (gh-2074).

    A module function's app records the module that holds it; an object's
    defaults to the first component and records the module only when given
    (gh-187); a subcommand app records its commands. Each defaults its name:
    the function's, or the project's.
    """
    pkg = C.project_name(cfg)
    if function_ is not None:
        mod, _fn = _find_fn(cfg, function_, module)
        return C.app_entry(
            target,
            name or function_,
            function=function_,
            module=mod or module,
        )
    if commands:
        return C.app_entry(target, name or pkg, commands=commands)
    if object_ is None and C.components(cfg):
        object_ = C.components(cfg)[0]
    return C.app_entry(
        target, name or pkg, object_=object_, module=module, flags=flags or ()
    )


def _refuse_a_taken_name(cfg: dict, entry: dict, named: bool) -> None:
    """Refuse an app whose name another ``[[app]]`` row holds (gh-2074).

    An app is keyed by its name, so a second one under it would be a second
    row `jm remove app` could not tell apart -- and before gh-2074 it was a
    replacement that orphaned the first app's files. *named* is whether the
    author chose the name: a default one that collides is answered with
    `--name`.
    """
    name = entry["name"]
    other = next((e for e in C.apps(cfg) if e["name"] == name), None)
    if other is None:
        return
    held = f"the {other.get('target')} app '{name}'"
    if named:
        raise _report.Refusal(
            f"an app named '{name}' already exists ({held}), and an app's"
            f" name is unique in the manifest: to replace it, run"
            f" `jm remove app {name}` first."
        )
    raise _report.Refusal(
        f"this app's default name '{name}' is taken by {held}, and an app's"
        f" name is unique in the manifest: give this one its own with"
        f" `--name`, or run `jm remove app {name}` first."
    )


def _refuse_a_shared_module(root: Path, cfg: dict, entry: dict) -> None:
    """Refuse a console app whose ``cli.py`` another console app writes.

    A console app's module is the ``cli.py`` of its package
    (:func:`_console_module`), not a file named after the app, so two in one
    package would write one file, and the first app's entry point would run
    the second's CLI (gh-2074).
    """
    if entry["target"] != "console":
        return
    path, _ = _console_module(root, cfg, entry)
    for other in C.apps(cfg):
        if other.get("target") != "console":
            continue
        if _console_module(root, cfg, other)[0] != path:
            continue
        rel = path.relative_to(root).as_posix()
        raise _report.Refusal(
            f"the console app '{other['name']}' already writes {rel}, and a"
            " console app's module is the `cli.py` of its package, so this"
            f" one would overwrite it: run `jm remove app {other['name']}`"
            " first, or pick another `--target`."
        )


def run(
    root: Path,
    cfg: dict | None = None,
    *,
    target: str = "c",
    name: str | None = None,
    object_: str | None = None,
    function_: str | None = None,
    module: str | None = None,
    flags: list[dict] | None = None,
    commands: list[dict] | None = None,
    argc_argv: bool = False,
) -> list[Path]:
    """`jm app`: declare one more app, as an ``[[app]]`` row, and scaffold it.

    gh-2074: the row is APPENDED. The manifest held one ``[app]`` table, so
    a second `jm app` replaced the first and left its files owned by
    nothing. A name already taken is refused (:func:`_refuse_a_taken_name`),
    and so is a console app whose module another one writes
    (:func:`_refuse_a_shared_module`); `jm remove app` is the route for both.

    Returns every path this run wrote, whether or not its bytes changed.
    `apply` replays each row (:func:`replay`) and decides what to report by
    comparing those paths' bytes before and after (gh-1474, gh-1477), so a
    second apply over an unchanged app prints nothing; `jm app` itself
    reports each write as it happens.
    """
    if cfg is None:
        cfg_path = root / C.FILENAME
        if not LK.exists(
            cfg_path, LK.check("whether a path run asks about is there")
        ):
            print(
                f"error: no {C.FILENAME} found in {root}.\n"
                "Run 'just-makeit new' first.",
                file=sys.stderr,
            )
            sys.exit(1)
        cfg = C.load(root)

    pkg = C.project_name(cfg)
    if not pkg:
        print(
            "error: [project].name missing from just-makeit.toml.",
            file=sys.stderr,
        )
        sys.exit(1)

    if target not in TARGETS:
        print(
            f"error: unknown target '{target}'. Use c, console, or pep723.",
            file=sys.stderr,
        )
        sys.exit(1)

    entry = _declare(
        cfg, target, name, object_, function_, module, flags, commands
    )
    # Asked before anything is declared or printed; `_plan` asks again for
    # `apply`'s replay of a row this did not write.
    _exit_if_missing(cfg, entry)
    _refuse_a_taken_name(cfg, entry, named=name is not None)
    _refuse_a_shared_module(root, cfg, entry)
    # Persisted before codegen: the C App block is rendered from every C
    # row, this one included.
    C.add_app(cfg, entry)

    print(f"just-makeit: scaffolding app '{entry['name']}' (target={target})")
    print()
    written = _scaffold(root, cfg, entry, argc_argv)

    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")
    print()
    _print_summary(target, root, entry["name"], pkg)
    return [*written, root / C.FILENAME]


def replay(root: Path, cfg: dict) -> list[Path]:
    """Re-render every app the ``[[app]]`` rows declare, quietly.

    gh-184: the recorded apps, not a default one. The verb's own progress is
    swallowed: the caller reports these writes by the bytes they leave
    (gh-1477), so an unchanged app says nothing. The warning that edits were
    discarded goes to stderr and is not swallowed; it fires only when the
    bytes differ.

    One call for every command that must leave the apps `apply` writes:
    `apply` itself, and `jm config version` (gh-2069), whose new version a
    PEP 723 script carries.

    Returns
    -------
    list of Path
        Every path the replay wrote (see :func:`run`); empty when the
        manifest records no app.
    """
    written: "list[Path]" = []
    with contextlib.redirect_stdout(io.StringIO()):
        for entry in C.apps(cfg):
            written += _scaffold(root, cfg, entry)
    return written


def remove(root: Path, cfg: dict, entry: dict) -> "list[Path]":
    """Take *entry*'s app out of the tree; *cfg* still holds its row.

    The app's file goes, unless its bytes are not what jm renders for the
    row: then the author edited it, and it is kept, as `jm remove method`
    keeps an authored body (gh-2074). So is one jm cannot render any more,
    because the manifest no longer declares its source -- there is nothing
    to tell an edit from. Then the target's wiring: a C app's lines in the
    App block, a console app's ``[project.scripts]`` entry.

    A PEP 723 script's ``requires-python`` line is jm's slot, not the
    author's (gh-2631): the render carries the project's floor NOW, and the
    file the one `apply` last wrote. Raising the floor and removing before
    `apply` must not read as an edit, so that line is compared as rendered
    (:func:`_floor_as_rendered`).

    Returns the files kept.
    """
    from ._remove import _rm

    kept: "list[Path]" = []
    path = _app_file(root, cfg, entry)
    rendered = (
        _main_file(root, cfg, entry)[1]
        if _missing(cfg, entry) is None
        else None
    )
    if (
        LK.is_file(path, LK.check("whether a path remove asks about is there"))
        and _floor_as_rendered(path.read_text(encoding="utf-8"), rendered)
        != rendered
    ):
        kept.append(path)
    else:
        _rm(path)
    rest = {**cfg, "app": [e for e in C.apps(cfg) if e is not entry]}
    if entry["target"] == "c":
        app_dir = INC.app_path(root)
        if (
            LK.is_dir(
                app_dir, LK.check("whether a path remove asks about is there")
            )
            and not LK.is_symlink(
                app_dir, LK.check("whether a path remove asks about is there")
            )
            and not any(app_dir.iterdir())
        ):
            _rm(app_dir)
        cmake = root / "CMakeLists.txt"
        if LK.is_file(
            cmake, LK.check("whether a path remove asks about is there")
        ) and _splice_cmake(cmake, rest, root):
            print(f"  update  {cmake}")
    elif entry["target"] == "console":
        # gh-2906: pyproject.toml through the one write guard.
        from ._apply import holding

        with holding(cfg, root, [root / "pyproject.toml"]) as _h:
            _drop_pyproject_script(root, entry["name"])
        if _h.changed:
            print(f"  update  {root / 'pyproject.toml'}")
    return kept


#: A PEP 723 script's floor line, as the three templates spell it.
_FLOOR_LINE = re.compile(r'^# requires-python = "[^"\n]*"$', re.M)


def _floor_as_rendered(text: str, rendered: "str | None") -> str:
    """*text* with its PEP 723 floor line replaced by *rendered*'s.

    Only when both carry exactly one such line; otherwise *text* as is, so
    a C or console app, or a script whose floor line the author removed or
    doubled, is compared byte for byte.

    >>> old = '# /// script\\n# requires-python = ">=3.9"\\nx = 1\\n'
    >>> new = old.replace(">=3.9", ">=3.12")
    >>> _floor_as_rendered(old, new) == new
    True
    >>> _floor_as_rendered(old + "y = 2\\n", new) == new
    False
    >>> _floor_as_rendered("int main;\\n", None)
    'int main;\\n'
    """
    if rendered is None:
        return text
    want = _FLOOR_LINE.findall(rendered)
    if len(want) != 1 or len(_FLOOR_LINE.findall(text)) != 1:
        return text
    return _FLOOR_LINE.sub(lambda _m: want[0], text)


def _drop_pyproject_script(root: Path, name: str) -> bool:
    """Remove ``[project.scripts] <name>`` from pyproject.toml; True if it
    was there. The reverse of :func:`_update_pyproject_scripts`."""
    pyproject = root / "pyproject.toml"
    if not LK.exists(
        pyproject,
        LK.absent(
            "whether a path _drop_pyproject_script writes or reads is there"
        ),
    ):
        return False
    try:
        import tomlkit as _tk
    except ModuleNotFoundError:
        return False
    doc = _tk.loads(pyproject.read_text(encoding="utf-8"))
    scripts = doc.get("project", {}).get("scripts")
    if scripts is None or name not in scripts:
        return False
    del scripts[name]
    if not scripts:
        del doc["project"]["scripts"]
    _textio.write_text(pyproject, _tk.dumps(doc))
    return True


def _write_app(path: Path, rendered: str, verb: str) -> None:
    """Write one app source, naming any edit an `update` discards (gh-1912).

    The loss is the same on every face: `jm app` and every `jm apply` regenerate
    the file wholesale, so an edit made since the last write is gone. Before
    this, only the C face said so (gh-962); the console and pep723 faces
    overwrote without a word. The check is here, in the one path all three
    write through, so no face can skip it. It runs only when the bytes differ,
    so a re-run over an untouched scaffold stays quiet.
    """
    if (
        verb == "update"
        and LK.exists(
            path,
            LK.absent("whether a path _write_app writes or reads is there"),
        )
        and path.read_text(encoding="utf-8") != rendered
    ):
        _report.warn(
            f"{path}: this app is regenerated from its [[app]] row in the"
            " manifest, by `jm app` and by every `jm apply`, and your edits to"
            " it have just been discarded. Nothing preserves a body here — put"
            " custom logic in a component (`jm method`) and call it from the"
            " generated code, or keep your own copy outside the generated"
            " paths."
        )
    _write_guarded(path, rendered, verb)


def _run_c(
    root: Path, cfg: dict, entry: dict, main_c: Path, rendered: str
) -> list[Path]:
    main_c.parent.mkdir(parents=True, exist_ok=True)
    # gh-962: this file is regenerated wholesale, by `jm app` AND by every
    # `jm apply` (the replay re-runs the verb from `[[app]]`). Nothing
    # preserves a body here the way `_restore_c_function_bodies` preserves
    # `_core.c`, and there is no `_extra.c` escape hatch for an app — so an
    # edit is simply lost. Say so at the moment it happens, naming the file.
    #
    # Reported rather than refused: refusing would leave a stale app no command
    # could refresh, and `apply`'s whole contract is to reconcile. The author
    # is told what was discarded and where the logic belongs instead.
    #
    # Only when the bytes actually differ, so a re-run over an untouched
    # scaffold — which is most of them — stays quiet.
    _existed = LK.exists(
        main_c, LK.absent("whether a path _run_c writes or reads is there")
    )
    # gh-1336: through the SHARED guard, so a slot no context filled is
    # refused here the way `_init` already refuses it. This face wrote the
    # raw token into C -- `"error: /*<<create_name>>*/() failed\n"` -- which
    # compiles, because it lands inside a string literal, and ships jm's
    # template syntax in a user-facing message.
    #
    # gh-962: the verb is computed BEFORE the write. It was after, so
    # `exists()` was trivially true and a first-time scaffold announced
    # itself as `update`.
    _write_app(main_c, rendered, "update" if _existed else "create")

    name = entry["name"]
    tgt = _exe_targets(cfg, root)[name]
    if tgt != name:
        print(
            f"  note: target name '{name}' is already used by another target; "
            f"using exe target '{tgt}' (binary stays '{name}')."
        )
    cmake = root / "CMakeLists.txt"
    if LK.exists(
        cmake, LK.absent("whether a path _run_c writes or reads is there")
    ):
        if _splice_cmake(cmake, cfg, root):
            print(f"  update  {cmake}")
        return [main_c, cmake]
    else:
        out_name = (
            f"\n    set_target_properties({tgt} PROPERTIES OUTPUT_NAME {name})"
            if tgt != name
            else ""
        )
        print(
            f"  note: CMakeLists.txt not found — add this manually:\n"
            f"    add_executable({tgt} {INC.APP_DIR}/{name}.c){out_name}\n"
            f"    target_link_libraries({tgt} PRIVATE "
            f"{_link_target(cfg, entry)})"
        )
        return [main_c]


def _run_console(
    root: Path, cfg: dict, entry: dict, cli_py: Path, rendered: str
) -> list[Path]:
    # gh-962's twin, still live here: `exists()` was read AFTER the write,
    # so this always said `update`. gh-1336 routes it through the shared
    # guard, which is also where the ordering gets fixed.
    _verb = (
        "update"
        if LK.exists(
            cli_py,
            LK.absent("whether a path _run_console writes or reads is there"),
        )
        else "create"
    )
    _write_app(cli_py, rendered, _verb)

    name = entry["name"]
    dotted = _console_module(root, cfg, entry)[1]
    # gh-2906: pyproject.toml through the one write guard.
    from ._apply import holding

    with holding(cfg, root, [root / "pyproject.toml"]) as _h:
        updated = _update_pyproject_scripts(root, name, dotted)
    if (
        updated
        and not _h.changed
        and LK.is_file(
            root / "pyproject.toml",
            LK.absent("whether a path _run_console writes or reads is there"),
        )
    ):
        return [cli_py]
    if updated:
        print(f"  update  {root / 'pyproject.toml'}")
        return [cli_py, root / "pyproject.toml"]
    print(
        f"  note: add to pyproject.toml manually:\n"
        f"    [project.scripts]\n"
        f'    {name} = "{dotted}:main"'
    )
    return [cli_py]


def _run_pep723(script: Path, rendered: str) -> list[Path]:
    # Same pair as above: the guard, and the verb read before the write.
    _verb = (
        "update"
        if LK.exists(
            script,
            LK.absent("whether a path _run_pep723 writes or reads is there"),
        )
        else "create"
    )
    _write_app(script, rendered, _verb)
    return [script]


def _print_summary(target: str, root: Path, name: str, pkg: str) -> None:
    if target == "c":
        print("Done!  C executable scaffold created.")
        print(f"  Build:  make && ./build/{name}")
    elif target == "console":
        print("Done!  Console script scaffold created.")
        print("  Install:  pip install -e .")
        print(f"  Run:      {name} --help")
    else:
        print(f"Done!  PEP 723 script created: {name}.py")
        print(f"  Run:      uv run {name}.py --help")
        print(f"  Share:    distribute {name}.py — no install needed")
        print(f"  Note:     requires {pkg} on PyPI")
