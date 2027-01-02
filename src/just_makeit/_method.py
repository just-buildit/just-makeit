"""
_method.py — `just-makeit method` command.

Adds a named execute method to an existing object:

    just-makeit method nco execute_cf32 --module dsp \\
        --arg-type void --return-type "float _Complex" --variable-output

For --variable-output methods:
  - NumPy owns each call's output arrays (gh-600 multi-output, gh-604 single)
    — no instance buffer, no freelist, no liveness tracking. See
    docs/memory-ownership.md for the policy and the measurements behind it.
  - Appends <<component>>_<name>_max_out() + <<component>>_<name>() stubs to _core.c
  - Declarations go into _core.h via <<method_decls>> placeholder (regenerated)

For fixed-output methods:
  - Appends a simple stub for <<component>>_<name>() to _core.c
"""

from __future__ import annotations

from . import _textio

import re
import sys
from pathlib import Path

from . import _config as C
from . import _csym as CSYM
from . import _borrow
from . import _outbuf
from . import _record
from . import _glue
from . import _render as R
from . import _stubs as S
from . import _types as T

from . import _report
from . import _init
from . import _keys
from ._builtins import (
    builtin_method_names,
    is_builtin_symbol,
    require_param_names,
    member_name_errors,
    reserved_python_members,
    withdraw_overridden_builtin,
)
from ._init import (
    _inject_decls_into_core_h,
    standalone_extra_include,
)
from ._object import _regenerate_module, kept
from . import _linkcheck
from . import _incpath as INC
from ._context._diagnostics import (
    DEFAULT_COUNT_TYPE,
    append_tail,
    method_raises,
    method_errno_errors,
    method_short_count_errors,
    method_status_out_errors,
    short_count_input,
    method_why_errors,
)
from ._keys import is_set, truthy

# gh-805 §B: the return types on which `_rc < 0` is a meaningful test.
# Enumerated rather than derived from `_CTYPE_META[...]["kind"] == "int"`,
# because that predicate is true of `size_t` and every `uint*_t` — the exact
# set where the generated comparison is always false and therefore silent.
# `bool` and `ptrdiff_t` are int-kind too and equally wrong here.
SIGNED_INT_RETURNS = frozenset(
    {"int", "int8_t", "int16_t", "int32_t", "int64_t"}
)


def _params_as_dicts(params) -> "list[dict]":
    """*params* as manifest param tables, copied.

    gh-432: `run` takes dict params (the apply replay's full-fidelity form,
    preserving per-param keys like capsule/header/out) alongside the CLI's
    ``(name, type[, default[, out]])`` tuples; this is the one reading of
    both, so every use is uniform -- the gh-2559 refusal, which runs before
    the normalisation, included.

    Examples
    --------
    >>> _params_as_dicts([("x", "float[]", "", True)])
    [{'name': 'x', 'type': 'float[]', 'out': True}]
    >>> _params_as_dicts([("g", "double", "1")])
    [{'name': 'g', 'type': 'double', 'default': '1'}]
    """
    out: "list[dict]" = []
    for p in params or ():
        if isinstance(p, dict):
            out.append(dict(p))
            continue
        entry = {"name": p[0], "type": p[1]}
        if len(p) > 2 and p[2]:
            entry["default"] = p[2]
        # gh-1491: the CLI's `--out-param` rides in a 4th slot.
        if len(p) > 3 and p[3]:
            entry["out"] = True
        out.append(entry)
    return out


def count_why_not(
    method: str,
    *,
    variable_output: bool,
    count_type: str = "",
    error_negative: bool = False,
    error_sentinel: str = "",
    error_on_empty: bool = False,
    varargs: bool = False,
    manual_stub: bool = False,
    codec: str = "",
    writes_out: bool = False,
    return_type: str = "",
    result_shape: str = "",
) -> str:
    """Why the keys that read a returned COUNT cannot take effect.

    gh-2012. The kernel's one return value is the count, so a refusal has to
    be a value no count can be. Two declarations say which, by the C
    library's own convention: ``error_negative`` over a SIGNED `count_type`
    (``rc < 0`` raises, ``rc >= 0`` is the count -- doppler's negative
    ``DP_ERR_*`` codes), and ``error_sentinel`` naming one value of an
    unsigned ``size_t`` count (``SIZE_MAX``, for a library that cannot change
    an ABI). ``error_on_empty`` reads zero, independently of either.

    Every combination that would be stored and then read by nobody is
    refused here, because accept-and-ignore is how gh-1996 shipped a key
    that changed nothing. Asked by `run`, which both ``jm method`` and
    ``apply``'s replay call, so the two refuse alike.

    The signed set is `SIGNED_INT_RETURNS`, the one the scalar
    ``error_negative`` gate reads: the same question (can ``_rc < 0`` be
    true?) about the same C value.

    gh-2559: a method's return is a count on a second shape -- a scalar
    method that fills a caller's ``out=`` array param (*writes_out*) and
    returns how many elements it wrote, which reaches Python as an int.
    There ``error_sentinel`` is read too, by the same emitter, and held to
    the same rules: the count is ``size_t`` (*return_type*, which on this
    shape IS the count's type), a signed one refuses with
    ``error_negative`` instead, and a binding that never reads the return
    -- a *result_shape* such as ``--status-return``, or *varargs*,
    *manual_stub*, *codec* -- refuses it. ``count_type`` stays the
    ``variable_output`` key: here ``return_type`` already says it.

    Parameters
    ----------
    method : str
        The method's name, for the message.
    variable_output, count_type, error_negative, error_sentinel, \
error_on_empty
        The declaration. An empty *count_type* is the default, ``size_t``.
    varargs, manual_stub, codec
        The shapes that win over ``variable_output`` and never read the
        count: each renders its own binding, so a count key on one is
        silently inert. (``batch`` is the fourth, and refuses every key its
        binding does not read, these among them: `batch_why_not`.)
    writes_out : bool, optional
        The method takes an ``out = true`` array param (gh-2559).
    return_type : str, optional
        The kernel's return type, read only on the *writes_out* shape.
    result_shape : str, optional
        The flag of a result that replaces the plain return (``--single``,
        ``--status-return``, ...), or ``""``: such a binding never returns
        the kernel's value, so it has no count to compare.

    Returns
    -------
    str
        One sentence for ``error:``, or ``""`` when the declaration holds.

    Examples
    --------
    >>> count_why_not("m", variable_output=True)
    ''
    >>> count_why_not("m", variable_output=True, count_type="int64_t",
    ...               error_negative=True)
    ''
    >>> count_why_not("m", variable_output=True, error_sentinel="SIZE_MAX")
    ''
    >>> why = count_why_not("m", variable_output=True, error_negative=True)
    >>> "count_type is size_t, which cannot be negative" in why
    True
    >>> count_why_not("m", variable_output=False, error_sentinel="SIZE_MAX",
    ...               writes_out=True, return_type="size_t")
    ''
    >>> why = count_why_not("m", variable_output=False,
    ...                     error_sentinel="SIZE_MAX", writes_out=True,
    ...                     return_type="int64_t")
    >>> "use --error-negative" in why
    True
    """
    ct = count_type or DEFAULT_COUNT_TYPE
    signed = ct in SIGNED_INT_RETURNS
    declared = [
        k
        for k, v in (
            ("count_type", count_type and ct != DEFAULT_COUNT_TYPE),
            ("error_sentinel", error_sentinel),
            ("error_on_empty", error_on_empty),
        )
        if v
    ]
    if variable_output and error_negative:
        declared.insert(0, "error_negative")
    who = f"method '{method}'"
    if not variable_output:
        # `error_negative` on a scalar method is the gh-805 key, gated by
        # the scalar checks in `run`; only the count's own keys are here.
        bad = [k for k in declared if k != "error_on_empty"]
        if bad == ["error_sentinel"] and writes_out:
            return _out_count_why_not(
                who,
                return_type,
                result_shape
                or (
                    "--varargs"
                    if varargs
                    else "--manual-stub"
                    if manual_stub
                    else "a codec"
                    if codec
                    else ""
                ),
            )
        if bad:
            return (
                f"{who}: {' and '.join(bad)} "
                f"{'describes' if len(bad) == 1 else 'describe'} the count "
                "a variable_output kernel returns, and this method returns "
                "none. Add --variable-output"
                + (
                    " (error_sentinel also reads the size_t count a method "
                    "returns beside an --out-param array)"
                    if "error_sentinel" in bad
                    else ""
                )
                + f", or drop {'it' if len(bad) == 1 else 'them'}."
            )
        return ""
    hides = (
        "--varargs"
        if varargs
        else "--manual-stub"
        if manual_stub
        else "a codec"
        if codec
        else ""
    )
    if hides and declared:
        return (
            f"{who}: {' and '.join(declared)} "
            f"{'reads' if len(declared) == 1 else 'read'} the count a "
            f"variable_output kernel returns, but {hides} renders its own "
            "binding, which never reads one. Drop one of the two."
        )
    if ct != DEFAULT_COUNT_TYPE and not signed:
        return (
            f"{who}: count_type {ct!r} is not a count jm reads. It is "
            f"{DEFAULT_COUNT_TYPE} (the default), or a signed integer with "
            f"error_negative: {', '.join(sorted(SIGNED_INT_RETURNS))}."
        )
    if error_negative and error_sentinel:
        return (
            f"{who}: error_negative and error_sentinel are two refusal "
            "values for one count. A signed count already refuses on every "
            "negative value; an unsigned one names its sentinel. Pick one."
        )
    if error_negative and not signed:
        return (
            f"{who}: error_negative reads a negative count, but its "
            f"count_type is {ct}, which cannot be negative. Declare the "
            "signed type the kernel returns (--count-type int64_t), or name "
            "an unsigned refusal value with --error-sentinel."
        )
    if error_sentinel and signed:
        return (
            f"{who}: error_sentinel names a refusal value of an unsigned "
            f"count, but count_type is {ct}. A signed count refuses with a "
            "negative value: use --error-negative instead."
        )
    if signed and not error_negative:
        return (
            f"{who}: count_type {ct} is signed, but nothing reads its sign: "
            "a negative count would reach the size_t length unread. Add "
            "--error-negative, or keep the default size_t count."
        )
    return ""


def _out_count_why_not(who: str, return_type: str, shape: str) -> str:
    """Why ``error_sentinel`` cannot read an ``out=`` method's count.

    gh-2559. The `count_why_not` rules for a sentinel, asked of the second
    shape whose return is a count: a scalar method filling a caller's
    ``out=`` array. *return_type* is the count's C type there, so it is held
    where ``count_type`` is held on a ``variable_output`` method -- an
    unsigned ``size_t``, never a signed type -- and *shape* names a binding
    that never compares the kernel's return, or is ``""``.

    Examples
    --------
    >>> _out_count_why_not("method 'm'", "size_t", "")
    ''
    >>> "status" in _out_count_why_not("method 'm'", "size_t",
    ...                                "--status-return")
    True
    """
    if shape:
        return (
            f"{who}: error_sentinel reads the count the kernel returns, but "
            f"{shape} renders a binding that never returns it. Drop one of "
            "the two."
        )
    if return_type in SIGNED_INT_RETURNS:
        return (
            f"{who}: error_sentinel names a refusal value of an unsigned "
            f"count, but the method returns {return_type}. A signed count "
            "refuses with a negative value: use --error-negative instead."
        )
    if return_type != DEFAULT_COUNT_TYPE:
        return (
            f"{who}: error_sentinel reads the count an --out-param method "
            f"returns, which is {DEFAULT_COUNT_TYPE}; this method returns "
            f"{return_type!r}. Declare --return-type {DEFAULT_COUNT_TYPE}, "
            "or drop it."
        )
    return ""


def batch_why_not(method: str, carried) -> str:
    """Why a ``batch`` method cannot carry *carried*, or ``""``.

    gh-2261. A batch method is a 1:1-rate block transform, and the binding
    renders it ahead of every other result shape, so a key outside
    `_keys.BATCH_METHOD_KEYS` -- the ones its binding, prototype, stub and
    benchmark read -- would be stored in the manifest and generate nothing:
    a capacity no prototype takes, a status nobody raises, a param nobody
    parses. Or worse, a declaration that does not compile (``variable_output``
    renders a counted ``_core.c`` stub under a ``void`` prototype, gh-2200)
    or a crash (a record return has no ndarray dtype). Every one is refused
    by this one table rather than by a check per key, so a key added later
    is refused on a batch row until the batch binding reads it.

    Asked by `run`, which both ``jm method`` and ``apply``'s replay call, so
    the two front doors refuse alike, before anything is written.

    Parameters
    ----------
    method : str
        ``<object>.<method>``, for the message.
    carried : iterable of str
        The manifest keys the method declares with a non-default value.

    Returns
    -------
    str
        One sentence for ``error:``, or ``""`` when every key is one a batch
        method reads.

    Examples
    --------
    >>> batch_why_not("o.run", ["arg_type", "batch", "nogil"])
    ''
    >>> why = batch_why_not("o.run", ["batch", "max_out", "params"])
    >>> why.split(":")[0]
    "method 'o.run'"
    >>> "max_out and params have no effect on a batch method" in why
    True
    """
    stray = sorted(set(carried) - _keys.BATCH_METHOD_KEYS)
    if not stray:
        return ""
    # The keys that shape the call; the rest name or document the method.
    reads = ", ".join(
        sorted(
            _keys.BATCH_METHOD_KEYS
            - _keys.METHOD_NON_SIGNATURE_KEYS
            - {"batch"}
        )
    )
    one = len(stray) == 1
    return (
        f"method '{method}': {' and '.join(stray)} "
        f"{'has' if one else 'have'} no effect on a batch method. Its "
        "binding is a 1:1 block transform that reads only "
        f"{reads}, so jm would store {'it' if one else 'them'} and generate "
        f"nothing. Drop {'it' if one else 'them'}, or drop `batch` for a "
        f"shape that reads {'it' if one else 'them'}."
    )


def result_shape(m: dict) -> str:
    """The result shape the binding renders method *m* as.

    gh-2250. ``make_methods_ctx`` picks ONE shape per method, in this
    order, and a key belonging to another shape is never read:

    - ``varargs`` / ``manual_stub`` -- the author writes the binding;
    - ``codec`` -- generated from the ``[codec.X]`` table alone;
    - ``batch`` -- a 1:1 block transform (gh-179);
    - ``variable_output`` -- an array sized by the kernel's count;
    - ``single`` / ``records`` -- one record by value, or a list of them;
    - ``borrow`` -- a view the kernel lends (gh-1312);
    - ``fixed`` -- everything else: a scalar or ``void`` return, with any
      ``status_return``, ``error_negative``, ``multi_output`` or
      ``out_type``.

    `_keys.RESULT_SHAPE_KEYS` names, per key, the shapes that read it.

    Examples
    --------
    >>> result_shape({"name": "m", "variable_output": True})
    'variable_output'
    >>> result_shape({"name": "m", "result_fields": [{"name": "a"}],
    ...               "single": True})
    'single'
    >>> result_shape({"name": "m", "result_fields": [{"name": "a"}],
    ...               "variable_output": True, "record_dtype": "rec_t"})
    'variable_output'
    >>> result_shape({"name": "m", "out_type": "float"})
    'fixed'
    """
    for key in ("varargs", "manual_stub", "codec", "batch", "variable_output"):
        if is_set(m, key):
            return key
    if m.get("result_fields") and not _record.is_record_array(
        truthy(m.get("variable_output")),
        m.get("record_dtype"),
        truthy(m.get("borrow")),
    ):
        return "single" if truthy(m.get("single")) else "records"
    return "borrow" if _borrow.is_borrow(m) else "fixed"


def method_input(m: dict) -> str:
    """What the binding of method *m* reads its input length from.

    gh-2313. One of three answers:

    - ``"block"`` -- an input ARRAY the binding acquires: a block
      ``arg_type`` (every ``batch``, ``variable_output`` and record shape
      takes its input as ``const T *in, size_t n``), a ``T[]`` ``arg_type``,
      or an array param that is not the caller's buffer to write. ``strict``
      reads it (gh-1426 B).
    - ``"count"`` -- no input at all, so the binding synthesizes a leading
      count (`_gluedoc.synthesizes_count`, and an input-less ``batch``).
      ``count_default`` and ``count_name`` size and name it (gh-657,
      gh-1074).
    - ``""`` -- neither: scalars only, nothing, or a binding jm does not
      write.

    `_keys.INPUT_SIDE_KEYS` names, per key, the answer that reads it.

    Examples
    --------
    >>> method_input({"name": "m", "arg_type": "float", "batch": True})
    'block'
    >>> method_input({"name": "m", "return_type": "float", "batch": True})
    'count'
    >>> method_input({"name": "m", "variable_output": True})
    'count'
    >>> method_input({"name": "m", "arg_type": "float"})
    ''
    >>> method_input({"name": "m", "params": [{"name": "v",
    ...                                        "type": "float[]"}]})
    'block'
    >>> method_input({"name": "m", "params": [{"name": "y", "out": True,
    ...                                        "type": "float[]"}]})
    ''
    """
    from . import _gluedoc

    shape = result_shape(m)
    if shape in ("varargs", "manual_stub", "codec"):
        return ""
    arg_type = str(m.get("arg_type") or "void")
    has_arg = arg_type != "void"
    if shape == "batch":
        # A batch binding parses `x` or a count and nothing else (gh-2259).
        return "block" if has_arg else "count"
    params = m.get("params") or []
    if has_arg and (
        shape in ("variable_output", "single", "records")
        or T.is_array_param_type(arg_type)
    ):
        return "block"
    if any(
        T.is_array_param_type(str(p.get("type", "")))
        and not T.param_writable(p)
        for p in params
    ):
        return "block"
    if _gluedoc.synthesizes_count(
        variable_output=shape == "variable_output",
        arg_type=arg_type,
        params=params,
        no_count=truthy(m.get("no_count")),
    ):
        return "count"
    return ""


#: How a refusal names each `result_shape`.
_SHAPE_NAMES = {
    "varargs": "a --varargs method (its binding is yours)",
    "manual_stub": "a --manual-stub method (its binding is yours)",
    "codec": "a codec method (its binding is the codec's)",
    "batch": "a batch method",
    "variable_output": "a variable_output method",
    "single": "a --single record method",
    "records": "a list-of-records method",
    "borrow": "a --borrow method",
    "fixed": "a fixed-output method",
}

#: Why `status_return` has nothing to read on a shape that has no int status
#: in its return, and what to declare instead (gh-2250).
_NO_STATUS = {
    "variable_output": (
        "its kernel returns the output COUNT. To refuse through it, declare "
        "a signed --count-type with --error-negative, or --error-sentinel, "
        "or --error-on-empty"
    ),
    "single": "its kernel returns the record itself, by value",
    "records": (
        "its kernel returns the number of records it wrote; to refuse, "
        "return them through --variable-output --record-dtype, whose count "
        "takes --error-negative or --error-sentinel"
    ),
    "borrow": (
        "its kernel returns the pointer it lends: a NULL already raises, "
        "and --status-fn maps why"
    ),
}


def shape_keys_why_not(method: str, m: dict) -> str:
    """Why *m* carries a key its shape's binding does not read, or ``""``.

    gh-2202 / gh-2250 / gh-2313: the #1408 family. A key read on only some
    shapes was accepted on every one, stored in the manifest, and read by
    nobody -- ``none_on_empty`` on a scalar, ``status_return`` on a record
    (whose refusing kernel's error code then became a result), ``strict``
    with no input array, ``count_default`` beside an input that sizes the
    call. The shapes that read each key are DECLARED, in
    `_keys.RESULT_SHAPE_KEYS` and `_keys.INPUT_SIDE_KEYS`, and asked of
    `result_shape` and `method_input`; this refuses every other pairing.

    ``status_return`` also needs an integer return to read: ``void`` did not
    compile, and a floating return was truncated to ``int`` and tested.

    Asked by `run`, which both ``jm method`` and ``apply``'s replay call,
    so the two front doors refuse alike, before anything is written.
    A ``batch`` row's stray keys are `batch_why_not`'s, asked first.

    Parameters
    ----------
    method : str
        ``<object>.<method>``, for the message.
    m : dict
        The method's manifest entry, with its params as tables.

    Returns
    -------
    str
        One sentence for ``error:``, or ``""``.

    Examples
    --------
    >>> shape_keys_why_not("o.m", {"name": "m", "return_type": "float",
    ...                            "none_on_empty": True}).split(".")[1]
    "m': none_on_empty has no effect on a fixed-output method"
    >>> shape_keys_why_not("o.m", {"name": "m", "return_type": "int",
    ...                            "status_return": True, "out_type": "u8"})
    ''
    >>> "nothing to read" in shape_keys_why_not(
    ...     "o.m", {"name": "m", "status_return": True, "single": True,
    ...             "result_fields": [{"name": "a", "type": "int"}]})
    True
    >>> "has no input array" in shape_keys_why_not(
    ...     "o.m", {"name": "m", "arg_type": "float", "strict": True})
    True
    """
    who = f"method '{method}'"
    shape = result_shape(m)
    for key, reads in _keys.RESULT_SHAPE_KEYS.items():
        if not is_set(m, key) or shape in reads:
            continue
        if key == "status_return" and shape in _NO_STATUS:
            return (
                f"{who}: status_return reads the kernel's int return as a "
                f"status, and {_SHAPE_NAMES[shape]} has nothing to read: "
                f"{_NO_STATUS[shape]}. Drop status_return."
            )
        return (
            f"{who}: {key} has no effect on {_SHAPE_NAMES[shape]}. It is "
            f"read only by {' and '.join(_SHAPE_NAMES[s] for s in sorted(reads))}"
            ", so jm would store it and generate nothing. Drop it."
        )
    rt = str(m.get("return_type") or "float _Complex")
    if (
        truthy(m.get("status_return"))
        and T._CTYPE_META.get(rt, {}).get("kind") != "int"
    ):
        return (
            f"{who}: status_return reads the kernel's return as an integer "
            f"status (0 is success), and {rt!r} is not an integer. Declare "
            "the integer the kernel returns: --return-type int."
        )
    side = method_input(m)
    stray = [
        k
        for k, want in _keys.INPUT_SIDE_KEYS.items()
        if is_set(m, k) and want != side
    ]
    if not stray:
        return ""
    one = len(stray) == 1
    has = (
        "takes its input as an array"
        if side == "block"
        else "synthesizes a count to size its call"
        if side == "count"
        else "has no input array and synthesizes no count"
    )
    readers = "; ".join(
        f"{k} reads "
        + (
            "an input array (a block arg_type or an array param)"
            if _keys.INPUT_SIDE_KEYS[k] == "block"
            else "the count an input-less variable_output or batch method "
            "synthesizes"
        )
        for k in stray
    )
    return (
        f"{who}: {' and '.join(stray)} {'has' if one else 'have'} no effect: "
        f"the method {has}, and {readers}. Drop {'it' if one else 'them'}."
    )


# gh-805 §A2: what a C function name may be.
_C_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _block_in_elem_disp(arg_type: str) -> str:
    """Display ctype of a block-input element for the ``const T *in`` lowering.

    A block method's input is always ``const <elem> *in, size_t n_in``. When
    ``arg_type`` is given as an array (``"float _Complex[]"``) the ``[]`` must
    be stripped to the element type, or the rendered prototype/cast becomes the
    invalid ``const float _Complex[] *in`` (gh-139). A scalar ``arg_type`` is
    already its own element type.
    """
    if T.is_array_param_type(arg_type):
        return T.array_elem_ctype(arg_type)
    return arg_type


def _out_elem_disp(return_type: str, out_type: str | None = None) -> str:
    """Display ctype of a variable-output buffer's *element*.

    A variable-output method writes into a ``<elem> *out`` buffer, so a ``T[]``
    return type (or ``out_type``) must be reduced to its element ``T`` — else
    the prototype/stub render the invalid ``T[] *out`` (the array-input
    ``const T[] *in`` counterpart fixed in gh-139). A scalar type is already
    its own element type, so this is a no-op for the common case.
    """
    src = out_type if out_type else return_type
    if src.endswith("[]"):
        src = src[:-2]
    return src


def _max_out_extra_decl(params: "list | None", max_out_args) -> str:
    """The C parameters ``max_out_args`` adds to ``*_max_out()`` (gh-3171).

    Spelled after the count exactly as the kernel's prototype spells them.

    >>> _max_out_extra_decl([("x", "float[]"), ("c", "double")], ["c"])
    ', double c'
    >>> _max_out_extra_decl([("x", "float[]"), ("c", "double[]")], ["c"])
    ', const double *c, size_t c_len'
    >>> _max_out_extra_decl([("x", "float[]")], None)
    ''
    """
    extra = _outbuf.max_out_params(max_out_args, params)
    return "".join(f", {p}" for p in T.c_param_parts(extra))


def _max_out_count_param(
    arg_type: str, params: list | None, no_count: bool = False
) -> "tuple[str, str | None]":
    """gh-607: the count parameter ``*_max_out()`` takes, mirroring the
    shape's own kernel count argument — the same value the binding is about
    to pass to the kernel — rather than inventing a fourth name for the same
    concept.

    Returns ``(decl, name)``: ``decl`` is the C parameter text to append
    (``", size_t n_in"``); ``name`` is the identifier the stub body
    suppresses/uses, or ``None`` for the all-scalar-params shape, whose
    kernel has no size-bearing argument to mirror — ``max_out`` stays
    zero-arg for that shape (there is nothing to pass).

    gh-2233: and ``None`` under ``no_count``, for the same reason: that
    method's kernel takes no count, so its bound is the state's alone.
    """
    params = params or []
    if no_count:
        return "", None
    if arg_type != "void":
        return ", size_t n_in", "n_in"
    for p in params:
        pn, pt = (p["name"], p["type"]) if isinstance(p, dict) else p[:2]
        if T.is_array_param_type(pt):
            return f", size_t {pn}_len", f"{pn}_len"
    if not params:
        return ", size_t n", "n"
    return "", None


def _refuse_note(error_sentinel: str, count_type: str) -> str:
    """The ``IMPLEMENT`` note's clause saying how a count refuses.

    gh-2012 / gh-2559: one wording for both shapes whose return is a count
    -- a ``variable_output`` kernel and an ``out=`` method's ``size_t``.

    >>> _refuse_note("SIZE_MAX", "size_t")
    ', or SIZE_MAX to refuse'
    >>> _refuse_note("", "int64_t")
    ', or a negative error code'
    >>> _refuse_note("", "size_t")
    ''
    """
    if error_sentinel:
        return f", or {error_sentinel} to refuse"
    if count_type in SIGNED_INT_RETURNS:
        return ", or a negative error code"
    return ""


def _methods_c_stub_variable(
    component: str,
    name: str,
    arg_type: str,
    return_type: str,
    multi_output: list[str],
    params: list | None = None,
    out_type: str | None = None,
    max_out: int = 0,
    pass_capacity: bool = False,
    count_default: str = "",
    count_name: str = "",
    c_fn: str = "",
    *,
    csym: str,
    count_type: str = DEFAULT_COUNT_TYPE,
    error_sentinel: str = "",
    no_count: bool = False,
    max_out_fn: str = "",
    max_out_args: "list | None" = None,
) -> str:
    """Generate _core-level C stubs for a variable-output method.

    ``max_out`` (when > 0) makes the generated ``<comp>_<name>_max_out``
    return that integer literal instead of the ``return 0; /* placeholder */``
    stub.  Saves the user from hand-writing the obvious upper bound for
    detector / event-emitter shapes (gh-65 follow-up; Phase 2 row).

    ``pass_capacity`` (gh-138) appends a trailing ``size_t max_out`` output
    capacity parameter, for a C API that bounds-checks the caller's buffer.

    gh-607: ``<comp>_<name>_max_out`` takes the same count parameter as the
    method's own kernel call (see :func:`_max_out_count_param`) — the
    binding calls it with exactly the value it is about to pass to the
    kernel, so ``0`` is an ordinary answer (e.g. "this call produces
    nothing"), not a "no information" sentinel.

    gh-2012: the kernel returns its count as *count_type* -- the type the
    ``_core.h`` declaration names, read from the same key -- and its
    ``IMPLEMENT`` note says how it refuses when the method declares a way:
    a negative code for a signed count, *error_sentinel* for an unsigned one.

    gh-2233: *no_count* drops the void-input shape's ``size_t n`` from the
    kernel and from ``_max_out``, which then take the state alone.

    gh-2680: *max_out_fn* names the capacity function when it is not the
    derived ``<c_fn>_max_out`` (`_config.method_max_out_symbol`).

    gh-3171: *max_out_args* names the params it takes after the count.
    """
    _entry = {"name": name, "fn": c_fn, "max_out_fn": max_out_fn}
    c_fn = C.method_c_symbol(csym, _entry)
    mo_fn = C.method_max_out_symbol(csym, _entry)
    ret_disp = _out_elem_disp(return_type, out_type)
    _refuse = _refuse_note(error_sentinel, count_type)
    has_arg = arg_type != "void"
    params = params or []

    if has_arg:
        arg_disp = _block_in_elem_disp(arg_type)
        # gh-1960: the params follow the input, as the prototype declares.
        step_param = f", const {arg_disp} *in, size_t n_in" + "".join(
            f", {p}" for p in T.c_param_parts(params)
        )
        suppress_in = "    " + " ".join(
            ["(void)in;", "(void)n_in;", *T.c_param_suppress(params)]
        )
    elif params:
        # gh-1491: through the one expansion, so a writable (`out`) array
        # param loses its `const` here exactly as it does in the header.
        step_param = ", " + ", ".join(T.c_param_parts(params))
        suppress_in = "    " + " ".join(T.c_param_suppress(params))
    elif no_count:
        # gh-2233: no count at all; the result is sized by the state.
        step_param = ""
        suppress_in = ""
    else:
        step_param = ", size_t n"
        suppress_in = "    (void)n;"

    all_extra = list(multi_output)
    extra_out_params = "".join(
        f", {rt} *out{i + 1}" for i, rt in enumerate(all_extra)
    )
    cap_param = ", size_t max_out" if pass_capacity else ""
    cap_suppress = " (void)max_out;" if pass_capacity else ""

    moc_decl, moc_name = _max_out_count_param(arg_type, params, no_count)
    moc_suppress = f" (void){moc_name};" if moc_name else ""
    # gh-3171: and the params its answer depends on.
    _extra = _outbuf.max_out_params(max_out_args, params)
    moc_decl += _max_out_extra_decl(params, max_out_args)
    moc_suppress += "".join(f" {s}" for s in T.c_param_suppress(_extra))
    moc_given = [
        *([moc_name] if moc_name else []),
        *(p["name"] if isinstance(p, dict) else p[0] for p in _extra),
    ]

    if max_out > 0:
        _max_out_head = f"/* Worst-case output count for {name}() — set via --max-out {max_out}. */"
        _max_out_body = f"    return {max_out};"
    else:
        _max_out_head = (
            "/* <<IMPLEMENT: return maximum possible output samples for"
            f" {name} given current state"
            + "".join(f" and {g}" for g in moc_given)
            + " >> */"
        )
        _max_out_body = "    return 0; /* placeholder */"
    lines = [
        _max_out_head,
        "size_t",
        f"{mo_fn}({csym}_state_t *state{moc_decl})",
        "{",
        f"    (void)state;{moc_suppress}",
        _max_out_body,
        "}",
        "",
        f"/* <<IMPLEMENT: process{' input and' if has_arg else ''} write results"
        f" into out[0..n_out-1]; return actual output count{_refuse} >> */",
        count_type,
        f"{c_fn}({csym}_state_t *state"
        f"{step_param}, {ret_disp} *out{extra_out_params}{cap_param})",
        "{",
        "    (void)state;",
        *([suppress_in] if suppress_in else []),
        # gh-600: the extra multi_output buffers are parameters too — omitting
        # them left a freshly scaffolded stub warning about unused `out1`
        # (an error under -Werror) before a line of user code is written.
        "    (void)out;"
        + "".join(f" (void)out{i + 1};" for i in range(len(all_extra)))
        + cap_suppress,
        "    return 0; /* placeholder */",
        "}",
    ]
    return "\n".join(lines) + "\n"


def _methods_c_stub_result_fields(
    component: str,
    name: str,
    arg_type: str,
    return_type: str,
    max_results: int = 64,
    params: list | None = None,
    c_fn: str = "",
    *,
    csym: str,
) -> str:
    """C stub for a method that returns a list of structs (result_fields).

    ``params`` expand into the signature exactly as they do in
    :func:`_build_method_prototype` (gh-594) — the stub *is* the definition
    that prototype declares, so the two must not drift.
    """
    c_fn = C.method_c_symbol(csym, {"name": name, "fn": c_fn})
    ret_disp = return_type
    has_arg = arg_type != "void"
    params = params or []
    if has_arg:
        arg_disp = _block_in_elem_disp(arg_type)
        step_param = f", const {arg_disp} *in, size_t n_in"
        suppress = "    (void)in; (void)n_in;"
    else:
        step_param = ""
        suppress = ""
    _p_parts = T.c_param_parts(params)
    if _p_parts:
        step_param += ", " + ", ".join(_p_parts)
        suppress += (
            ("" if not suppress else "\n")
            + "    "
            + " ".join(T.c_param_suppress(params))
        )
    lines = [
        "/* <<IMPLEMENT: push input, fill result[], return count >> */",
        "size_t",
        f"{c_fn}({csym}_state_t *state"
        f"{step_param}, {ret_disp} *result, size_t max_results)",
        "{",
        "    (void)state;",
        suppress,
        "    (void)result; (void)max_results;",
        "    return 0; /* placeholder */",
        "}",
    ]
    return "\n".join(lines) + "\n"


def _methods_c_stub_result_single(
    component: str,
    name: str,
    arg_type: str,
    return_type: str,
    params: list | None = None,
    c_fn: str = "",
    *,
    csym: str,
) -> str:
    """C stub for a method that returns one record struct by value (gh-244).

    The single-record sibling of :func:`_methods_c_stub_result_fields`: no
    ``results[]`` buffer / ``max_results`` — the kernel computes and returns one
    ``<return_type>`` value, which the binding unpacks into a named
    PyStructSequence.

    ``params`` expand into the signature as everywhere else (gh-594); before
    that fix this stub took only ``state``, while the generated binding called
    it with every declared param — a guaranteed "too many arguments".
    """
    c_fn = C.method_c_symbol(csym, {"name": name, "fn": c_fn})
    ret_disp = return_type
    has_arg = arg_type != "void"
    params = params or []
    if has_arg:
        arg_disp = _block_in_elem_disp(arg_type)
        step_param = f", const {arg_disp} *in, size_t n_in"
        suppress = "    (void)in; (void)n_in;"
    else:
        step_param = ""
        suppress = ""
    _p_parts = T.c_param_parts(params)
    if _p_parts:
        step_param += ", " + ", ".join(_p_parts)
        suppress += (
            ("" if not suppress else "\n")
            + "    "
            + " ".join(T.c_param_suppress(params))
        )
    lines = [
        "/* <<IMPLEMENT: compute and return the record >> */",
        ret_disp,
        f"{c_fn}({csym}_state_t *state{step_param})",
        "{",
        "    (void)state;",
        suppress,
        f"    {ret_disp} _r = {{0}};",
        "    return _r; /* placeholder */",
        "}",
    ]
    return "\n".join(lines) + "\n"


#: The one spelling of a stub's neutral ``return``, shared with the
#: module-function stub (gh-2755): `_types.zero_return`.
_zero_return = T.zero_return


def ends_in_return(body: str) -> bool:
    """Whether *body*'s last top-level statement is a ``return``.

    What decides whether an ``impl`` body is complete (gh-2248). Asking
    whether ``return`` appears anywhere read an early exit --
    ``if (n == 0) return 0;`` followed by more work -- as a body that
    returns, and the function then fell off its end. Read on the body with
    comments and literals blanked (`_docsync._code_mask`): the statement
    ending the body is everything after the ``;``, ``{`` or ``}`` before
    its own final ``;``, so a ``;`` or ``return`` in a comment or a
    string is not seen. A body ending in a block
    (``if/else``, a loop) does not end in a ``return``; the one appended
    after it is at worst unreachable, which compiles.

    Examples
    --------
    >>> ends_in_return("x = 1;\\nreturn x;  /* done */")
    True
    >>> ends_in_return("if (n == 0) return 0;\\nout[0] = 1;")
    False
    >>> ends_in_return("for (;;) { return 1; }")
    False
    >>> ends_in_return("if (n) { return 1; }\\nreturn 0;")
    True
    """
    from ._docsync import _code_mask

    mask = _code_mask(body).rstrip()
    # The final statement starts past the previous `;`, `{` or `}`: any
    # brace met walking back from a top-level `;` closes or opens a block
    # before it, so no depth needs tracking. A body ending in a block
    # leaves only its closing `}` there, which is not a `return`.
    start = max(mask.rfind(c, 0, len(mask) - 1) for c in ";{}") + 1
    # `Py_RETURN_NONE` and its siblings return too (a varargs body).
    return re.match(r"\s*(return|Py_RETURN_\w+)\b", mask[start:]) is not None


def impl_default_return(
    *,
    return_type: str,
    record_list: bool = False,
    variable_output: bool = False,
    arg_type: str = "void",
    params: list | None = None,
    no_count: bool = False,
    count_type: str = "",
    batch: bool = False,
    borrow: bool = False,
    max_out_fn: str,
    max_out_args: "list | None" = None,
) -> str:
    """The ``return`` that completes an ``impl`` body which has none.

    gh-2248. A body lifted from a reference function (``--impl``, or a
    manifest ``impl``) may end without a ``return`` where the method's
    kernel returns something; falling off its end compiles with at most a
    warning and returns garbage. jm appends this statement, the shape's
    own neutral value, deciding the shape in the order the stub dispatch
    in :func:`run` does:

    * a list of records (``result_fields``): ``0`` records;
    * ``variable_output``: the body filled the output it was handed, so
      the shape's own count -- the one ``_max_out`` mirrors from the
      kernel (:func:`_max_out_count_param`: ``n``, ``n_in``,
      ``<p>_len``) -- or, for a kernel with none (all-scalar params,
      gh-2233's ``no_count``), the bound the binding sized ``out`` with,
      ``<max_out_fn>(state)`` -- the capacity function,
      `_config.method_max_out_symbol` (gh-2680); cast to *count_type*
      unless ``size_t``;
    * a borrow: ``NULL``, which the binding raises on;
    * a batch: nothing, it returns ``void``;
    * any other -- a scalar, ``void``, one record by value (``single``):
      the zero the stub returns (:func:`_zero_return`), ``(<T>){0}`` for a
      record.

    Every non-void type has a zero to spell, so no shape is refused.

    Examples
    --------
    >>> impl_default_return(return_type="rec_t", max_out_fn="f_cap")
    'return (rec_t){0};'
    >>> impl_default_return(return_type="rec_t", record_list=True,
    ...                     max_out_fn="f_cap")
    'return 0;'
    >>> impl_default_return(return_type="float", variable_output=True,
    ...                     arg_type="float", max_out_fn="f_cap")
    'return n_in;'
    >>> impl_default_return(return_type="float", variable_output=True,
    ...                     no_count=True, count_type="int",
    ...                     max_out_fn="f_cap")
    'return (int)f_cap(state);'

    gh-3171: that bound is asked with its ``max_out_args``.

    >>> impl_default_return(return_type="float", variable_output=True,
    ...                     params=[("k", "int")], max_out_args=["k"],
    ...                     max_out_fn="f_cap")
    'return f_cap(state, k);'
    """
    if record_list:
        return "return 0;"
    if variable_output:
        count = _max_out_count_param(arg_type, params, no_count)[1]
        ctype = count_type or DEFAULT_COUNT_TYPE
        cast = "" if ctype == "size_t" else f"({ctype})"
        given = ", ".join(
            [
                "state",
                *T.c_param_names(_outbuf.max_out_params(max_out_args, params)),
            ]
        )
        return f"return {cast}{count or f'{max_out_fn}({given})'};"
    if borrow:
        return "return NULL;"
    if batch:
        return ""
    return _zero_return(return_type)


def _methods_c_stub_fixed(
    component: str,
    name: str,
    arg_type: str,
    return_type: str,
    multi_output: list[str] | None = None,
    params: list | None = None,
    out_type: str | None = None,
    batch: bool = False,
    borrow: bool = False,
    record_dtype: str = "",
    c_fn: str = "",
    *,
    csym: str,
    error_sentinel: str = "",
    short_count: str = "",
) -> str:
    """Generate a _core-level C stub for a fixed-output method.

    gh-2559: with *error_sentinel* the method returns the count it wrote
    into its ``out=`` array, and its ``IMPLEMENT`` note says so, and how it
    refuses, in `_refuse_note`'s words.

    gh-3207: *short_count* is the array input a ``short_count`` method's
    count is held to. The body returns its length, for a zero would be a
    refusal and a fresh scaffold would raise on every call.
    """
    c_fn = C.method_c_symbol(csym, {"name": name, "fn": c_fn})
    ret_disp = return_type
    has_arg = arg_type != "void"
    multi_output = multi_output or []
    params = params or []

    # gh-179: a batch (1:1-rate) method writes n outputs into `out` and returns
    # void — its stub must match the (state, const in *in, size_t n, out *out)
    # prototype, not the scalar fall-through.
    if batch:
        if has_arg:
            in_part = f", const {_block_in_elem_disp(arg_type)} *in, size_t n"
            sup = "    (void)state; (void)in; (void)n; (void)out;"
        else:
            in_part = ", size_t n"
            sup = "    (void)state; (void)n; (void)out;"
        c_params = f"{csym}_state_t *state{in_part}, {ret_disp} *out"
        return (
            f"/* <<IMPLEMENT: {name} (1:1-rate batch) >> */\n"
            f"void\n{c_fn}({c_params})\n{{\n{sup}\n}}\n"
        )

    # gh-1312: a borrow RETURNS a pointer into the state's own memory, so its
    # stub returns one -- `NULL`, which the binding turns into the declared
    # exception. The scalar fall-through below would emit a VALUE for a
    # pointer-returning function, which does not compile: "no foot-guns, all
    # green from day one" means the scaffold builds before the author has
    # written a line of it.
    if borrow:
        _bp = ([("x", arg_type)] if has_arg else []) + list(params)
        parts = T.c_param_parts(_bp)
        sep = ", " + ", ".join(parts) if parts else ""
        # The companion of the expansion, not a third copy of it: unpacking
        # each param as `(name, _)` suppressed a dict param's KEYS
        # (`(void)name;`) and never an array's `_len`.
        sup = "    (void)state;" + "".join(
            f" {s}" for s in T.c_param_suppress(_bp)
        )
        return (
            f"/* <<IMPLEMENT: {name} (borrowed view) >> */\n"
            f"{_borrow.element_type(record_dtype, ret_disp)} *\n"
            f"{c_fn}({csym}_state_t *state{sep})\n"
            f"{{\n{sup}\n"
            f"    /* Return a pointer into the state's own memory, or NULL\n"
            f"       to raise. The caller must not use the view after the\n"
            f"       release call that invalidates it. */\n"
            f"    return NULL;\n}}\n"
        )

    extra_params = "".join(
        f", {rt} *out{i + 1}" for i, rt in enumerate(multi_output)
    )
    extra_suppress = "".join(
        f" (void)out{i + 1};" for i in range(len(multi_output))
    )
    out_param = f", {out_type} *out" if out_type else ""
    out_suppress = " (void)out;" if out_type else ""

    if params:
        # gh-1272: the fourth copy of the expansion. Its `(void)n;` list
        # goes through `c_param_suppress`, the same door its two siblings
        # above use -- gh-1272 first spelled it out inline here, which made
        # a third answer to a question that already had one.
        _pp = ([("x", arg_type)] if has_arg else []) + list(params)
        param_parts = T.c_param_parts(_pp)
        suppress_parts = T.c_param_suppress(_pp)
        param_str = ", ".join(param_parts)
        c_params = (
            f"{csym}_state_t *state, {param_str}{extra_params}{out_param}"
        )
        suppress_names = " ".join(suppress_parts)
        suppress = (
            f"    (void)state; {suppress_names}{extra_suppress}{out_suppress}"
        )
    elif has_arg:
        if T.is_array_param_type(arg_type):
            elem_disp = T.array_elem_ctype(arg_type)
            c_params = (
                f"{csym}_state_t *state, "
                f"const {elem_disp} *x, size_t x_len{extra_params}{out_param}"
            )
            suppress = f"    (void)state; (void)x; (void)x_len;{extra_suppress}{out_suppress}"
        else:
            arg_disp = arg_type
            c_params = (
                f"{csym}_state_t *state, {arg_disp} x{extra_params}{out_param}"
            )
            suppress = (
                f"    (void)state; (void)x;{extra_suppress}{out_suppress}"
            )
    else:
        c_params = f"{csym}_state_t *state{extra_params}{out_param}"
        suppress = f"    (void)state;{extra_suppress}{out_suppress}"

    zero = _zero_return(return_type)
    ret_line = f"    {zero}" if zero else ""
    _note = (
        ": return the count written into out"
        + _refuse_note(error_sentinel, return_type)
        if error_sentinel
        else f": return how many of {short_count}_len were taken; fewer raises"
        if short_count
        else ""
    )
    if short_count:
        ret_line = f"    return {short_count}_len;"
    lines = [
        f"/* <<IMPLEMENT: {name}{_note} >> */",
        f"{ret_disp}",
        f"{c_fn}({c_params})",
        "{",
        suppress,
    ]
    if ret_line:
        lines.append(ret_line)
    lines.append("}")
    return "\n".join(lines) + "\n"


#: The comment jm stamps above every method stub it writes, and above no
#: built-in body.
#:
#: Anchored to column 0, which is the whole discriminator. The same marker
#: appears *indented* inside two built-in bodies — `create_assignments` and
#: `reset_assignments` fall back to `/* <<IMPLEMENT: initialise state >> */`
#: on a `--no-state` object — so an unanchored match would read those as
#: method stubs and hand the built-in's symbol to the method.
#:
#: Deliberately not matched on the text after the colon: only the fixed-shape
#: stub spells the method's name there. The variable-output shape writes
#: `process input and write results into out[...]` and the record shape
#: `compute and return the record`, so a name comparison recognises one stub
#: kind out of three and quietly misclassifies the other two.
_IMPLEMENT_MARKER = re.compile(r"^/\* <<IMPLEMENT:", re.M)


def already_provides(
    root: Path,
    component: str,
    c_fn: str,
    builtins: "frozenset[str]",
) -> str:
    """Where a *built-in* already provides *c_fn*, or ``""``.

    gh-994. A method may be named after something jm emits itself —
    ``reset``, ``destroy``, ``create``, ``step``, ``steps``, or the
    ``get_``/``set_`` accessor of a state field — and doppler declares
    ``reset`` that way in 28 objects, because a method entry is how a
    component's Python surface is written down. ``_core.c`` is create-only, so
    by the time ``jm method`` runs the built-in body is already in a file jm
    must not rewrite; appending the stub anyway puts two definitions of one
    symbol in it and the tree jm just wrote does not compile.

    Two questions have to agree before this returns anything, and getting
    either alone wrong is a shipped bug:

    - **Is the symbol one jm's own generator owns?** Answered by
      :mod:`._builtins` from the manifest, not by a reserved-word list —
      ``step`` is not a collision on a ``--no-step`` object and ``get_gain``
      is one only where ``gain`` is a scalar field.
    - **Is the definition in the tree the built-in's, or a method stub?** By
      the time this is asked a second time — a re-run, or an ``apply`` replay
      over a tree jm already materialized — the ``<comp>_reset`` in
      ``_core.c`` may be the *method's* stub. Reading only the symbol name
      there makes the method conclude it is already provided and skip its own
      prototype, and the tree fails to build with `implicit declaration of
      <comp>_<method>`. The ``/* <<IMPLEMENT: ... >> */`` comment jm stamps
      above a method stub, and above no built-in body, is what tells them
      apart — see :func:`_is_method_stub`.

    The header is consulted as well as the source: ``step`` is a ``static
    inline`` in ``_core.h`` and never appears in ``_core.c`` at all, so a
    source-only check misses exactly the case that fails as *conflicting
    types* rather than as a redefinition.
    """
    # Built-in symbols are spelled from the C stem, not the component name
    # (gh-1591). gh-1951: asked of the name, a `c_prefix` project -- `jm
    # new`'s default -- had none, and a method named after one appended a
    # second definition of it.
    if not is_builtin_symbol(
        CSYM.stem(C.load(root), component), c_fn, builtins
    ):
        return ""

    # `rx_reset(` sits at column 0 in a definition (the return type is on the
    # line above); a header declaration is `void rx_steps(...)`, and `step` is
    # `static inline float rx_step(...)`. An optional type prefix covers both.
    # The `^` anchor is what keeps an indented CALL from matching.
    pat = re.compile(
        rf"^(?:[A-Za-z_][A-Za-z0-9_ *]*\s+)?{re.escape(c_fn)}\s*\(", re.M
    )
    # `_core.c` is asked first and, when it has an answer, is the *only*
    # answer. A definition there settles ownership outright — the marker says
    # whose it is — and falling through to the header on a match that turned
    # out to be this method's own stub would then read the built-in's
    # *declaration*, which carries no marker and so reads as the built-in's no
    # matter who actually defines the symbol. The header is the fallback for
    # the one built-in that has no `_core.c` body at all: `step`, a `static
    # inline` in the header.
    src = Path(INC.src_rel(component, f"{component}_core.c", root))
    # gh-1583: the header's place depends on the project's layout.
    inc = Path(INC.core_rel(component, root))
    for rel, what in ((src, "defines"), (inc, "declares")):
        path = root / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        m = pat.search(text)
        if m is None:
            continue
        if _is_method_stub(text, m.start()):
            return ""
        return f"{rel.as_posix()} already {what} it"
    return ""


def _is_method_stub(text: str, at: int) -> bool:
    """Whether the definition beginning at *at* is a generated method stub.

    True when the nearest ``/* <<IMPLEMENT: ... >> */`` marker above it is
    *this* definition's — nothing but the return type sits between them, so a
    closing brace in the gap means the marker belongs to an earlier stub and
    this definition has none of its own.

    Only the nearest preceding marker is considered, for the same reason:
    every stub in the file carries one, so the first match found by an
    unanchored search would make every definition below the first stub look
    like a stub.
    """
    prev = None
    for m in _IMPLEMENT_MARKER.finditer(text, 0, at):
        prev = m
    if prev is None:
        return False
    return "}" not in text[prev.end() : at]


def _tree_has_symbol(root: Path, component: str, cfg: dict, sym: str) -> bool:
    """Whether *component*'s ``_core.c`` or ``_core.h`` already has *sym*.

    gh-2680. A definition or declaration at the start of a line (an
    optional type prefix, then the name and its parenthesis) -- the
    `already_provides` pattern, so an indented CALL does not count. Asked
    for an authored ``max_out_fn``, the author's existing capacity function.
    """
    pat = re.compile(
        rf"^(?:[A-Za-z_][A-Za-z0-9_ *]*\s+)?{re.escape(sym)}\s*\(", re.M
    )
    for path in (
        INC.src_path(root, component, cfg) / f"{component}_core.c",
        INC.core_h(root, component, cfg),
    ):
        if path.is_file() and pat.search(path.read_text(encoding="utf-8")):
            return True
    return False


def _refuse_impl(why: str) -> None:
    """Refuse an ``--impl`` body that no definition would receive (gh-1951)."""
    print(
        f"error: --impl has nowhere to put its body: {why}.", file=sys.stderr
    )
    sys.exit(1)


def tree_defines(root: Path, component: str, sym: str) -> bool:
    """Whether *component*'s C already DEFINES *sym* (a body, not a
    prototype).

    gh-1951. Asked of a method naming its own C function (``fn``): the
    author's existing code, or a sibling method sharing it, is what the
    binding calls, so jm writes no second definition. The same question,
    through the same readers, that `apply` asks before it splices a
    missing body: ``_core.c``, every other ``.c`` the component owns, and
    ``_core.h``.
    """
    from ._apply import _defines, component_core_sources

    core_c = INC.src_path(root, component) / f"{component}_core.c"
    texts = component_core_sources(root, component)
    if core_c.is_file():
        texts.append(core_c.read_text(encoding="utf-8"))
    return any(_defines(t, sym) for t in texts)


def _drop_definition(stub: str, sym: str) -> str:
    """*stub* without its definition of *sym*, and the comment above it.

    gh-2680. A stub's definition is a comment, a return type, ``<sym>(...)``,
    a braced body and a blank line, which this removes whole; a
    variable-output stub holds two (`_methods_c_stub_variable`).

    >>> s = ("/* c */\\nsize_t\\nf_cap(s *x)\\n{\\n    return 0;\\n}\\n\\n"
    ...      "int\\nf(void)")
    >>> _drop_definition(s, "f_cap")
    'int\\nf(void)'
    >>> _drop_definition("/* a */\\nint\\ng(void)\\n{\\n}\\n", "g")
    ''
    """
    # One comment at most: a `.*?` between `/*` and `*/` would reach back
    # over an earlier definition to that one's comment.
    pat = re.compile(
        rf"(?:^/\*(?:[^*]|\*(?!/))*\*/\n)?^[^\n]+\n{re.escape(sym)}\("
        rf".*?^\}}\n?\n?",
        re.M | re.S,
    )
    out, n = pat.subn("", stub, count=1)
    assert n == 1, stub
    return out


def _rerender_replay_bench(bench_c: Path, text: str) -> None:
    """Re-render the C benchmark in `apply`'s replay tree (gh-137, gh-1987).

    Only the replay calls this (``from_apply``): its tree is scratch, so the
    bench there is jm's own scaffold, and re-rendering it is how a bench
    `apply` materialises times the methods the manifest declares. The
    author's bench is never written by a verb.
    """
    if bench_c.exists():
        _textio.write_text(bench_c, text)
        print(f"  update  {bench_c}")


def _append_to_core_c(
    path: Path, stub: str, c_fn: str = "", provided_by: str = ""
) -> None:
    """Append a method stub to native/src/{comp}/{comp}_core.c.

    Skips the append when a built-in already provides *c_fn* (gh-994) — jm
    must never write two definitions of one symbol into a file it cannot
    rewrite afterwards. *provided_by* comes from :func:`already_provides`,
    which reads the header as well as the source: `step` is a `static inline`
    in the header and never appears in `_core.c` at all, so a source-only
    check misses it.
    """
    existing = path.read_text(encoding="utf-8")
    if c_fn and provided_by:
        print(f"  skip    {c_fn}() — {provided_by}")
        return
    _textio.write_text(path, existing + "\n" + stub)
    print(f"  update  {path}")


def _splice_varargs_source(
    cmake_path: Path,
    component: str,
    binding_file: str,
) -> None:
    """Add *binding_file* to the Python3_add_library line in CMakeLists.txt.

    Idempotent: does nothing if the file is already listed.  The splice
    targets the first occurrence of ``<component>_ext.c`` on the
    ``Python3_add_library`` line so it works whether the file was generated
    with the old template (no placeholder) or the new one.
    """
    import re

    text = cmake_path.read_text(encoding="utf-8")
    if binding_file in text:
        return  # already present
    # Match the Python3_add_library() call and append the new source before ')'
    pattern = re.compile(
        r"(Python3_add_library\("
        + re.escape(component)
        + r" MODULE WITH_SOABI"
        r"[^)]*?)(\))"
    )
    new_text = pattern.sub(
        lambda m: m.group(1) + f" {binding_file}" + m.group(2),
        text,
        count=1,
    )
    if new_text == text:
        return  # pattern not found, nothing to do
    _textio.write_text(cmake_path, new_text)
    print(f"  update  {cmake_path}")


def _write_varargs_core_c(
    path: Path,
    component: str,
    method_name: str,
    *,
    c_fn: str,
    csym: str,
    defined: bool = False,
    body: str | None = None,
) -> None:
    """Write the sacred *args/**kwargs binding file for a varargs method.

    *c_fn* is the function the binding calls (`_config.method_c_symbol`:
    the method's ``fn``, else ``<csym>_<name>``), and so the one this file
    defines (gh-1951: it defined ``<csym>_<name>`` whatever ``fn`` said,
    and nothing defined ``fn``). *defined* says the component already has
    a definition of it (`tree_defines`), so the file gets none: it is
    still written, since the build lists it. An existing file is the
    author's and is never rewritten -- a view overriding a parent's
    varargs method shares the parent's file -- only appended to.

    *body* is ``--impl``'s lifted body, completed by ``Py_RETURN_NONE``
    when it does not return (gh-1951: it was parsed and dropped).

    This file is compiled into the Python extension DSO (not the pure-C
    OBJECT library) so that it can use Python.h.  The user implements the
    body in the ``<<IMPLEMENT>>`` block.

    To access the component's C state inside the binding, cast ``self``:
      typedef struct { PyObject_HEAD; <comp>_state_t *handle; } CompObj;
      <comp>_state_t *state = ((CompObj *)self)->handle;
    """
    definition = (
        f"PyObject *\n"
        f"{c_fn}"
        f"(PyObject *self, PyObject *args, PyObject *kwargs)\n"
        f"{{\n"
        f"    (void)self; (void)args; (void)kwargs;\n"
        f"    Py_RETURN_NONE;\n"
        f"}}\n"
    )
    if body is None:
        definition = (
            f"/* <<IMPLEMENT: {method_name}(*args, **kwargs)\n"
            f" * Parse args/kwargs and return a PyObject *.\n"
            f" * Return NULL on error (exception must be set).\n"
            f" */\n" + definition
        )
    else:
        from . import _impl as I

        if not ends_in_return(body):
            body = body.rstrip("\n") + "\nPy_RETURN_NONE;"
        definition = I.inject_body_into_stub(definition, body)
    if path.exists():
        if defined:
            print(f"  skip    {c_fn}() — already defined")
            return
        old = path.read_text(encoding="utf-8")
        _textio.write_text(path, old + "\n" + definition)
        print(f"  update  {path}")
        return
    text = (
        f"/*\n"
        f" * {C.varargs_core_c(component, method_name)}"
        f" — varargs Python binding for {component}.{method_name}().\n"
        f" *\n"
        f" * Compiled into the Python extension DSO, not the pure-C core.\n"
        f" * To access the C state inside this function:\n"
        f" *   typedef struct {{ PyObject_HEAD;"
        f" {csym}_state_t *handle; }} Obj;\n"
        f" *   {csym}_state_t *state = ((Obj *)self)->handle;\n"
        f" */\n"
        f"#define PY_SSIZE_T_CLEAN\n"
        f"#include <Python.h>\n"
        f'#include "{INC.core_include(component, path)}"\n'
    )
    if not defined:
        text += "\n" + definition
    path.parent.mkdir(parents=True, exist_ok=True)
    _textio.write_text(path, text)
    print(f"  create  {path}")


def _build_method_prototype(
    component: str,
    name: str,
    *args,
    why: bool = False,
    status_out: bool = False,
    **kwargs,
) -> str:
    """The C prototype declaration(s) of a method, ``why`` included.

    `_shape_prototype` builds the declaration each result shape takes; a
    method declaring ``why = true`` (gh-2574) then gets `WHY_C_PARAM`
    LAST, through `append_why`, the one rule the binding's call and the
    ``_core.c`` stub (`why_stub`) are written by too. Every reader of a
    method's prototype -- the sacred header, the benchmark's call, the
    built-in collision check -- comes through here.

    *status_out* (gh-2584) puts ``int *status`` in front of it, through
    `append_tail`, the same call that places ``why``.
    """
    proto = _shape_prototype(component, name, *args, **kwargs)
    if not (why or status_out):
        return proto
    c_fn = C.method_c_symbol(
        kwargs["csym"], {"name": name, "fn": kwargs.get("c_fn", "")}
    )
    return append_tail(proto, c_fn, status=status_out, why=why)


def why_stub(
    stub: str, c_fn: str, *, why: bool = True, status_out: bool = False
) -> str:
    """A ``_core.c`` method stub taking ``why = true``'s parameter
    (gh-2574), and ``status_out = true``'s ahead of it (gh-2584).

    The trailing parameters appended to *c_fn*'s definition by
    `append_tail`, as the prototype's are, and ``(void)<name>;`` for each
    as the body's first statements, as every other parameter a stub does
    not read gets: a stub that refuses nothing writes no sentence and no
    cause.

    >>> print(why_stub("int\\nf(s_t *state)\\n{\\n    return 0;\\n}\\n", "f"))
    int
    f(s_t *state, const char **why)
    {
        (void)why;
        return 0;
    }
    <BLANKLINE>
    >>> why_stub("int\\nf(s_t *s)\\n{\\n    return 0;\\n}\\n", "f",
    ...          why=False, status_out=True).split("\\n")[1:4]
    ['f(s_t *s, int *status)', '{', '    (void)status;']
    """
    stub = append_tail(stub, c_fn, status=status_out, why=why)
    at = stub.index("{\n", stub.index(f"{c_fn}(")) + 2
    unused = ("status",) * status_out + ("why",) * why
    voids = "".join(f"    (void){n};\n" for n in unused)
    return f"{stub[:at]}{voids}{stub[at:]}"


def _shape_prototype(
    component: str,
    name: str,
    arg_type: str,
    return_type: str,
    variable_output: bool,
    multi_output: list[str],
    params: list,
    out_type: str | None = None,
    pass_capacity: bool = False,
    count_default: str = "",
    count_name: str = "",
    batch: bool = False,
    result_fields: list[dict] | None = None,
    single: bool = False,
    record_dtype: str = "",
    borrow: bool = False,
    c_fn: str = "",
    *,
    csym: str,
    count_type: str = DEFAULT_COUNT_TYPE,
    no_count: bool = False,
    max_out_fn: str = "",
    max_out_args: "list | None" = None,
) -> str:
    """Return C prototype declaration(s) for a method (no trailing newline).

    gh-805 §A2: *c_fn* is the C symbol to declare, defaulting to the derived
    ``<component>_<name>``. This is the declaration that lands in the SACRED
    ``_core.h``, so it is the half of the override that must be right — the
    definition in ``_core.c`` is written against it.

    gh-788: *record_dtype* names the POD struct a variable-output method
    writes rows of. It reaches the ``*out`` parameter through the same
    ``out_type`` slot every other element type uses, and it also suppresses
    the ``result_fields`` branch below — a record-dtype method carries
    ``result_fields`` for the dtype's columns, not for a list-of-records
    out-param pair, and this is the third of three places that distinction
    has to be drawn (the other two are ``make_methods_ctx``'s declaration
    chain and :func:`run`'s stub dispatch).

    gh-2012: a variable-output kernel returns its count as *count_type*
    (``size_t`` unless the method declares a signed one); its ``_max_out``
    sibling stays ``size_t``, a capacity and never a refusal.

    gh-2233: *no_count* declares the void-input kernel and its ``_max_out``
    without the ``size_t n`` the shape otherwise takes.

    gh-2680: the ``_max_out`` sibling is *max_out_fn* when the method names
    one, through `_config.method_max_out_symbol`.
    """
    _entry = {"name": name, "fn": c_fn, "max_out_fn": max_out_fn}
    c_fn = C.method_c_symbol(csym, _entry)
    mo_fn = C.method_max_out_symbol(csym, _entry)
    ret_disp = return_type
    has_arg = arg_type != "void"
    multi_output = multi_output or []
    params = params or []
    result_fields = result_fields or []

    # gh-244: a result_fields method returns a list of structs — the header
    # declaration must match _methods_c_stub_result_fields/_result_single's
    # shape (size_t count + results[]/max_results out-params, or one record
    # by value with `single`), not the generic scalar/array fallback below.
    if result_fields and not _record.is_record_array(
        variable_output, record_dtype, borrow
    ):
        # gh-594: the record shapes used to build their signature from
        # `arg_type` alone, silently dropping every declared `param`. The
        # binding passed them anyway, so a `single` method with params gave
        # "too many arguments to function" and a non-single one quietly
        # ignored params on both sides. Params expand here exactly as they do
        # for every other shape (T.c_param_parts) -- array -> ptr + `_len`.
        step_param = (
            f", const {_block_in_elem_disp(arg_type)} *in, size_t n_in"
            if has_arg
            else ""
        )
        _p_parts = T.c_param_parts(params)
        if _p_parts:
            step_param += ", " + ", ".join(_p_parts)
        if single:
            return f"{ret_disp} {c_fn}({csym}_state_t *state{step_param});"
        return (
            f"size_t {c_fn}({csym}_state_t *state"
            f"{step_param}, {ret_disp} *result, size_t max_results);"
        )

    # gh-179: a batch (1:1-rate) method is a block transform —
    # (state, const in *in, size_t n, out *out), or (state, size_t n, out *out)
    # for a void arg_type. The binding allocates `out` of length n and calls
    # this 4-arg (or 3-arg) form, so the prototype must match it, not the
    # scalar (state, T x) shape it would otherwise fall through to.
    if batch:
        in_part = (
            f", const {_block_in_elem_disp(arg_type)} *in, size_t n"
            if has_arg
            else ", size_t n"
        )
        return f"void {c_fn}({csym}_state_t *state{in_part}, {ret_disp} *out);"

    # gh-1312: a borrow RETURNS a pointer into memory the state owns rather
    # than filling one the caller sized. Placed with `batch` above the
    # variable_output / out-param shapes because it is the one shape whose
    # result is not an out-parameter at all -- falling through would declare
    # a kernel that writes where this one only lends.
    #
    # NULL is the author's failure signal (end of stream, interrupted, a
    # count the state can never satisfy), and the binding turns it into an
    # exception, so nothing here needs a status out-param.
    if borrow:
        _bparts = T.c_param_parts(
            ([("x", arg_type)] if has_arg else []) + list(params)
        )
        _bsep = ", " + ", ".join(_bparts) if _bparts else ""
        # gh-1310: `record_dtype` names the element, so it names this pointer.
        _belem = _borrow.element_type(record_dtype, ret_disp)
        return f"{_belem} *{c_fn}({csym}_state_t *state{_bsep});"

    extra_params = "".join(
        f", {rt} *out{i + 1}" for i, rt in enumerate(multi_output)
    )
    out_param = f", {out_type} *out" if out_type else ""
    cap_param = ", size_t max_out" if pass_capacity else ""

    if variable_output:
        if has_arg:
            # gh-1960: the params follow the block input, as in the record
            # branch above. Dropped here, they were dropped from the binding
            # too, and the two agreed with each other and with no stub.
            step_param = (
                f", const {_block_in_elem_disp(arg_type)} *in, size_t n_in"
            ) + "".join(f", {p}" for p in T.c_param_parts(params))
        elif params:
            # gh-1272: through `c_param_parts`, like the branch above. This
            # was one of FOUR inline copies of that expansion, which is why a
            # `path` parameter declared `path meta;` in the sacred header --
            # a pseudo-type reaching a copy that did not know it is not a C
            # type. One implementation, and the pseudo-types arrive on every
            # site at once.
            step_param = ", " + ", ".join(T.c_param_parts(params))
        else:
            # gh-2233: `no_count` takes none; the state sizes the result.
            step_param = "" if no_count else ", size_t n"
        out_disp = _out_elem_disp(return_type, record_dtype or out_type)
        moc_decl, _ = _max_out_count_param(arg_type, params, no_count)
        moc_decl += _max_out_extra_decl(params, max_out_args)  # gh-3171
        return "\n".join(
            [
                f"size_t {mo_fn}({csym}_state_t *state{moc_decl});",
                f"{count_type} {c_fn}({csym}_state_t *state"
                f"{step_param}, {out_disp} *out{extra_params}{cap_param});",
            ]
        )

    if params:
        # gh-1272: `x` expands by the same rule every declared param does, so
        # it goes through the same function -- named `x`, and prepended.
        parts = T.c_param_parts(
            ([("x", arg_type)] if has_arg else []) + list(params)
        )
        c_params = f"{csym}_state_t *state, {', '.join(parts)}{extra_params}{out_param}"
    elif has_arg:
        if T.is_array_param_type(arg_type):
            elem_disp = T.array_elem_ctype(arg_type)
            c_params = (
                f"{csym}_state_t *state, "
                f"const {elem_disp} *x, size_t x_len{extra_params}{out_param}"
            )
        else:
            c_params = (
                f"{csym}_state_t *state, {arg_type} x{extra_params}{out_param}"
            )
    else:
        c_params = f"{csym}_state_t *state{extra_params}{out_param}"

    return f"{ret_disp} {c_fn}({c_params});"


#: How a manifest method entry becomes the corresponding `run()` argument.
#:
#: Every entry is `key -> (coercion, default-when-absent)`, and the pair is the
#: point: a manifest that omits `nogil` and a caller that passes `nogil=False`
#: describe the same method, so comparing the raw `entry.get(key)` against the
#: argument would report a difference that is not one. A flag coerces through
#: `truthy` (gh-2120): `bool` read `nogil = "false"` as on. That false positive is
#: the failure mode a gh-1011 fix is most likely to introduce — refusing a
#: doc-only override because the parent's TOML simply did not mention a key.
#:
#: `tests/test_gh1012_view_signature_override.py` holds this to
#: `_keys.METHOD_SIGNATURE_KEYS`, so a new signature key cannot be added
#: without deciding how it compares.
_SIGNATURE_COERCIONS: dict = {
    "arg_type": (str, "void"),
    "return_type": (str, "float _Complex"),
    "variable_output": (truthy, False),
    "multi_output": (list, []),
    "params": (list, []),
    "out_type": (lambda v: v or "", None),
    "out_divisor": (int, 1),
    "batch": (truthy, False),
    "none_on_empty": (truthy, False),
    "strict": (truthy, False),
    "error_on_empty": (truthy, False),
    # gh-2012: the kernel's count type is in the C prototype, and the
    # sentinel decides what the binding raises on -- both part of the call.
    "count_type": (lambda v: v or DEFAULT_COUNT_TYPE, DEFAULT_COUNT_TYPE),
    "error_sentinel": (str, ""),
    # gh-3207: likewise what the binding raises on.
    "short_count": (truthy, False),
    # gh-3208: and how.
    "error_errno": (truthy, False),
    "error_filename": (str, ""),
    "why_fn": (str, ""),
    "result_fields": (list, []),
    "max_results": (int, 64),
    "single": (truthy, False),
    "record_name": (str, ""),
    "record_module": (str, ""),
    "record_dtype": (str, ""),
    # gh-2204: a second C symbol the binding calls after every kernel call,
    # and what decides whether the input is offered once or until it is used.
    "consumed_fn": (str, ""),
    "consumed_exact": (truthy, True),
    # gh-2680: the capacity function the binding sizes the output by, a
    # second C symbol it calls, like `consumed_fn` above.
    "max_out_fn": (str, ""),
    # gh-3171: what that function is given, part of its C signature.
    "max_out_args": (list, []),
    # gh-1312: all three are part of the CALL -- `borrow` decides whether
    # the kernel lends or fills, `borrow_count` which argument sizes the
    # view, `borrow_writeable` what the caller may do with it. Two objects
    # differing in any of them differ in the C symbol they need.
    "borrow": (truthy, False),
    "borrow_count": (str, ""),
    "borrow_writeable": (truthy, False),
    # gh-1418: also part of the call -- `status_fn` is a second C symbol the
    # binding invokes, and the rows decide which exceptions it can raise.
    "status_fn": (str, ""),
    "status_errors": (list, []),
    "releases": (list, []),
    "release_count": (str, ""),
    "py_return_type": (str, ""),
    "max_out": (int, 0),
    "varargs": (truthy, False),
    "manual_stub": (truthy, False),
    "pass_capacity": (truthy, False),
    "exact_max_out": (truthy, False),
    "short_out": (truthy, False),
    "count_default": (str, ""),
    "count_name": (str, ""),
    "no_count": (truthy, False),
    "out_cols": (str, ""),
    "nogil": (truthy, False),
    "status_return": (truthy, False),
    "error_negative": (truthy, False),
    # gh-2574: the kernel takes a trailing `const char **why` -- part of
    # its C signature, so two methods differing in it differ in the call.
    "why": (truthy, False),
    # gh-2584: the kernel takes `int *status` -- part of its signature too.
    "status_out": (truthy, False),
    "error": (str, ""),
    "error_message": (str, ""),
    "codec": (str, ""),
    "sink_fn": (str, ""),
}


def _signature_differences(
    parent: dict, declared: "frozenset[str] | None" = None, **incoming
) -> "list[str]":
    """Signature keys where `incoming` disagrees with the `parent` entry.

    *declared* names the keys the caller actually stated. `None` means "all of
    them", which is right for a direct call where every argument is explicit.
    It matters because **only the caller knows what it left out**: by the time
    values reach here, `_apply._replay_method` has already substituted this
    function's own defaults for keys the manifest never had, so an entry
    declaring nothing but `doc` arrives indistinguishable from one declaring
    `arg_type = "void"`. Comparing those manufactured values is what refused a
    hand-written doc-only override — the same absence-is-not-a-difference trap
    as below, one layer out, on the path both issues were filed from.

    Both sides go through the SAME coercion, which is why this compares
    reliably: the parent arrives as raw TOML (where a bool may be `true` or
    `"true"`, and an absent key means "the default"), the caller's values
    arrive already typed, and normalising only one of them is how a comparison
    like this reports differences that do not exist.

    `extra_args` has no row of its own because `_config.load` already reads
    it as `params` (gh-2208) — comparing both would ask the same question
    twice and answer it differently when only one is set.
    """

    def _norm(coerce, raw):
        if raw is None:
            return None
        try:
            return coerce(raw)
        except (TypeError, ValueError):
            return raw

    differing = []
    for key, value in incoming.items():
        if declared is not None and key not in declared:
            continue  # never stated, so it inherits — not a difference
        coerce, default = _SIGNATURE_COERCIONS[key]
        # Absence is spelled two different ways and BOTH mean "the default":
        # the parent's TOML simply omits the key, while `run`'s own signature
        # defaults several of these to None (`params`, `result_fields`,
        # `out_type`). Collapsing only the first is not enough — it reported
        # `params` as differing on every doc-only override, because the
        # manifest had no `params` key and the caller passed None.
        theirs = _norm(coerce, parent.get(key, default))
        mine = _norm(coerce, default if value is None else value)
        if theirs != mine:
            differing.append(key)
    return sorted(differing)


def _run_view_override(
    root: Path,
    object_name: str,
    method_name: str,
    module: "str | None",
    view: str,
    doc: str,
    error_message: str,
) -> bool:
    """Record a view's override of a member its parent has (gh-2498).

    Returns False when *method_name* is not such a member -- an added
    method, or a view or object that does not exist -- so `run` carries on
    and reports it the way it always has.

    The entry written is what the caller stated and nothing more: ``name``
    with ``doc`` and/or ``error_message``. The parent's signature is NOT
    copied into it (gh-504 copied it), because `_config.
    resolved_view_methods` reads the parent's entry under it every time,
    so a later change to the parent's signature reaches the view too, and
    a ``jm method --view`` and a hand-written ``[[<obj>.views.methods]]``
    are the same entry.

    ``error_message`` replaces the parent's only where the parent raises
    one: it is the text of a refusal, and a member with no refusal (a
    built-in, or a method declaring none) would carry it inert.
    """
    if not (root / C.FILENAME).exists():
        return False
    cfg = C.load(root)
    module = C.resolve_module(cfg, object_name, module)
    view_entry = C._find_view(cfg, object_name, view) if module else None
    entry = {"name": method_name}
    if doc:
        entry["doc"] = doc
    if error_message:
        entry["error_message"] = error_message
    if view_entry is None or not C.is_view_override(cfg, object_name, entry):
        return False
    if method_name in C.view_exclude_methods(view_entry):
        return False  # `run` refuses the contradiction, by name
    target = f"'{method_name}' on view '{view}'"
    if method_name in {m["name"] for m in C.view_methods(view_entry)}:
        raise _report.Refusal(f"view '{view}' already overrides {target}.")
    if len(entry) == 1:
        raise _report.Refusal(
            f"{target} states nothing to override. A view's entry for a "
            "member its parent has takes a doc and/or an error_message."
        )
    parent = next(
        (m for m in C.methods(cfg, object_name) if m["name"] == method_name),
        {},
    )
    if error_message and not method_raises(parent):
        raise _report.Refusal(
            f"{target}: error_message is the text of a refusal, and "
            f"'{object_name}.{method_name}' declares none (error_negative, "
            "status_return, error_on_empty, error_sentinel or short_count), "
            "so the "
            "message could never be raised."
        )
    C.add_view_method(cfg, object_name, view, entry)
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")
    _regenerate_module(root, cfg, module, C.project_name(cfg))
    print()
    what = " and ".join(k for k in entry if k != "name")
    shares = C.view_member_doc_keys(cfg, object_name)[method_name]
    print(
        f"Done!  View '{view}' overrides the {what} of '{method_name}'"
        f" (shares the parent's {shares})."
    )
    return True


@_linkcheck.after
def run(
    root: Path,
    object_name: str,
    method_name: str,
    module: str | None,
    arg_type: str,
    return_type: str,
    variable_output: bool,
    multi_output: list[str],
    params: list[tuple[str, str]] | None = None,
    out_type: str | None = None,
    out_divisor: int = 1,
    impl_body: str | None = None,
    batch: bool = False,
    no_bench: bool = False,
    none_on_empty: bool = False,
    strict: bool = False,
    error_on_empty: bool = False,
    count_type: str = "",
    error_sentinel: str = "",
    short_count: bool = False,
    error_errno: bool = False,
    error_filename: str = "",
    why_fn: str = "",
    result_fields: list[dict] | None = None,
    max_results: int = 64,
    single: bool = False,
    record_name: str = "",
    record_module: str = "",
    record_doc: str = "",
    record_dtype: str = "",
    consumed_fn: str = "",
    consumed_exact: bool = True,
    borrow: bool = False,
    borrow_count: str = "",
    borrow_writeable: bool = False,
    status_fn: str = "",
    status_errors: list[dict] | None = None,
    releases: list[str] | None = None,
    release_count: str = "",
    py_return_type: str = "",
    max_out: int = 0,
    varargs: bool = False,
    manual_stub: bool = False,
    pass_capacity: bool = False,
    exact_max_out: bool = False,
    count_default: str = "",
    count_name: str = "",
    no_count: bool = False,
    out_cols: str = "",
    short_out: bool = False,
    nogil: bool = False,
    status_return: bool = False,
    fn: str = "",
    max_out_fn: str = "",
    max_out_args: "list | None" = None,
    error_negative: bool = False,
    why: bool = False,
    status_out: bool = False,
    error: str = "",
    error_message: str = "",
    doc: str = "",
    from_apply: bool = False,
    author_root: Path | None = None,
    view: str = "",
    codec: str = "",
    sink_fn: str = "",
    #: Signature keys the caller actually stated, for a view override.
    #: `None` means every argument below is explicit — correct for a direct
    #: call, and wrong for a replay, where absent manifest keys have already
    #: become this function's defaults. Only the caller can tell them apart.
    declared: "frozenset[str] | None" = None,
) -> None:
    # gh-2261: every argument as passed, read before any local is bound, so
    # the batch refusal below asks about every signature key there is,
    # rather than a list of them kept here that a new key would miss.
    _args = dict(locals())
    C.require_name(method_name, "method")  # gh-625
    # gh-2889: a `--single` record whose `--return-type` struct is declared
    # (`[[<obj>.records]]`, this component's or another's) takes its
    # columns from the declaration. Resolved HERE, before any check or
    # render reads them, and through the one resolver every other face
    # asks; the manifest row keeps only what this command line stated
    # (`_stated_fields`), so the declaration stays the one copy.
    _stated_fields = list(result_fields or [])
    if single and not result_fields and (root / C.FILENAME).is_file():
        result_fields = _record.resolved(
            {"single": True, "return_type": return_type},
            C.record_scope(C.load(root), object_name),
        ).get("result_fields")
    # gh-2498: an entry stating nothing but a doc or a refusal's message is
    # an OVERRIDE of a member the parent has, never a new method -- decided
    # before any check below reads this command's defaults as a signature.
    if (
        view
        and not fn
        and declared is not None
        and declared <= C.VIEW_OVERRIDE_KEYS
        and _run_view_override(
            root, object_name, method_name, module, view, doc, error_message
        )
    ):
        return
    # gh-2261: a batch method reads a fixed set of keys (`_keys.
    # BATCH_METHOD_KEYS`); any other is refused here, first and before
    # anything is written, for `jm method` and `apply` alike. The carried
    # keys are the ones differing from their default, compared exactly as a
    # view override's are (an empty parent is "every key at its default").
    # `record_doc` is the one non-signature key a batch row may not carry.
    if batch:
        _batch_why = batch_why_not(
            f"{object_name}.{method_name}",
            _signature_differences(
                {}, None, **{k: _args[k] for k in _SIGNATURE_COERCIONS}
            )
            + (["record_doc"] if record_doc else []),
        )
        if _batch_why:
            raise _report.Refusal(_batch_why)
    # gh-910: the method's parameters and result fields, before this command
    # writes any C. `C.save`'s gate catches them either way, but this command
    # renders the binding and the stub before it saves, so without this a
    # refused `--param gaïn:double` still reached the generated source.
    C.require_declared_names(
        {
            object_name: {
                "methods": [
                    {
                        "name": method_name,
                        "params": C.as_named_tables(params),
                        "result_fields": C.as_named_tables(result_fields),
                        **(
                            {"record_name": record_name} if record_name else {}
                        ),
                    }
                ]
            }
        }
    )
    # gh-1512: a param named after a C identifier the wrapper declares
    # (`self`, `_kwlist`, an array's `x_len`, ...) does not compile. Refused
    # here, before the binding is rendered, for the CLI and `apply` alike.
    require_param_names(
        f"method '{method_name}'",
        params,
        outbuf=bool(variable_output or out_type),
        multi_output=bool(multi_output),
        # gh-2027: the input is read as `x`, a binding local like any param.
        # A manual stub, a varargs method and a codec method have no input
        # of jm's to collide with.
        arg_type="void" if (manual_stub or varargs or codec) else arg_type,
    )
    # gh-788: `record_dtype` is only meaningful as the element type of a
    # variable-output result, and the dtype cannot be built without the
    # member list. Both are checked here rather than left to fail later as a
    # C compile error in the user's tree, where the cause is several
    # generated files away from the symptom.
    if record_dtype:
        if not (variable_output or borrow):
            # gh-1310: `record_dtype` names the ELEMENT TYPE. Who owns the
            # buffer is a separate question, and the two owners are refused
            # together above -- but both produce an ARRAY of records, so both
            # can carry one. Requiring `variable_output` was a flag standing
            # in for a second question: it held only while every record array
            # happened to be variable-output.
            print(
                "error: --record-dtype names the ELEMENT TYPE of an array "
                "result,\n"
                "so it needs a result that is an array. Add "
                "--variable-output\n"
                "(the kernel fills a buffer sized for the call) or --borrow\n"
                "(the kernel returns a pointer into memory the state already "
                "owns).",
                file=sys.stderr,
            )
            sys.exit(1)
        # gh-1407: the "needs columns" gate moved DOWN, to where the manifest
        # is loaded -- `[[<obj>.records]]` can supply them now, and what is
        # declared is a property of the project rather than of this command
        # line. It still runs before anything is written.
        if single:
            print(
                "error: --record-dtype and --single are different results.\n"
                "--single returns ONE record as a named tuple; "
                "--record-dtype returns\n"
                "an ARRAY of records as a structured ndarray. Pick one.",
                file=sys.stderr,
            )
            sys.exit(1)
    # gh-1159: an empty result read as a refusal. Refused here for the same
    # reason as the pair below -- both spellings compile, and the wrong one is
    # silent.
    if error_on_empty:
        if not variable_output:
            print(
                "error: --error-on-empty describes a variable_output result.\n"
                "A method that is not variable_output has a status to carry: "
                "use\n--status-return (non-zero raises) or --error-negative "
                "(negative raises).",
                file=sys.stderr,
            )
            sys.exit(1)
        if none_on_empty:
            print(
                "error: --none-on-empty and --error-on-empty read the same "
                "zero two\nopposite ways. --none-on-empty says an empty "
                "result is a normal answer\nand returns None; "
                "--error-on-empty says the kernel REFUSED and raises.\n"
                "Pick one.",
                file=sys.stderr,
            )
            sys.exit(1)

    # gh-1540: `multi_output` adds a trailing `<T> *outN` per extra value
    # (gh-600), but only some result shapes render them. On these three the
    # key was accepted and stored, and then no prototype, binding or stub
    # used it: the declared outputs silently vanished. Refused here, before
    # anything is written, so the CLI and `apply` agree (gh-1408). A batch
    # method was the third; it refuses every key it does not read, this one
    # among them, in `batch_why_not` above (gh-2261).
    if multi_output:
        _mo_shape = (
            "--single"
            if single
            else "--result-field"
            if result_fields and not record_dtype and not borrow
            else ""
        )
        if _mo_shape:
            print(
                f"error: method '{method_name}': --multi-output has no effect "
                f"on a {_mo_shape} method.\n"
                "Its result shape has no slot for extra outputs, so jm would "
                "store them\nand generate nothing. Drop --multi-output "
                "(`multi_output` in the manifest),\nor return them another "
                "way: a plain or --variable-output method\ncarries each extra "
                "output as a trailing `<T> *outN`.",
                file=sys.stderr,
            )
            sys.exit(1)

    # gh-805 §B: value-or-negative-error. Checked here rather than left to
    # render, because each of these produces C that COMPILES and is wrong —
    # the failure mode this key exists to remove.
    if error_negative:
        if status_return:
            print(
                "error: --error-negative and --status-return make opposite "
                "claims about\nthe return value. --status-return says the int "
                "is ONLY a status (non-zero\nraises); --error-negative says it "
                "is a VALUE unless negative. Pick one.",
                file=sys.stderr,
            )
            sys.exit(1)
    # gh-2012: on a `variable_output` method the int `error_negative` reads
    # is the COUNT, whose C type is `count_type` (`return_type` names the
    # element), so it is not this block's question: `count_why_not` below
    # asks every one about the count, signedness included.
    if error_negative and not variable_output:
        if return_type not in SIGNED_INT_RETURNS:
            # An unsigned or non-integer return makes `_rc < 0` either
            # always-false or meaningless, and always-false is the version
            # that compiles, runs, and silently restores the bug. `kind ==
            # "int"` is NOT the test: it is true of `size_t` and every
            # `uint*_t` too, which is exactly the set that must be rejected.
            print(
                f"error: --error-negative needs a SIGNED integer return type; "
                f"{return_type!r}\ncannot be negative, so the error test would "
                f"never fire.\nUse one of: "
                f"{', '.join(sorted(SIGNED_INT_RETURNS))}.",
                file=sys.stderr,
            )
            sys.exit(1)
        # The fourth member of this set, and the one review caught: every
        # non-scalar result shape builds its return value somewhere else, so
        # `error_negative` was accepted, written to the manifest, and then
        # silently emitted nothing. That is the failure this feature's own
        # rejections exist to prevent, and the one gh-805 §G is about — a
        # declaration that lands where jm does not look for it, read back as
        # correct because reading the manifest is what reviewing it consists
        # of. Rejection rather than a warning, to match the three siblings.
        #
        # gh-2012: `--variable-output` left this list -- its count IS a
        # single int, once the method declares its signed type.
        _shape = (
            "--single"
            if single
            else "--record-dtype"
            if record_dtype
            else "--multi-output"
            if multi_output
            else "--out-type"
            if out_type
            else ""
        )
        if _shape:
            print(
                f"error: --error-negative needs a plain scalar int return, "
                f"but {_shape}\nbuilds an array or a record instead — there "
                "is no single int for the\nnegative test to read. Drop one "
                "of the two.",
                file=sys.stderr,
            )
            sys.exit(1)
    # gh-2012: the keys that read a variable_output COUNT -- its signed type,
    # its sentinel, `error_negative` over it -- refused together wherever one
    # could be stored and read by nobody. `error_on_empty` rides along for
    # the shapes that hide the count (`--batch` and friends); its own
    # non-variable_output refusal is above.
    _count_why = count_why_not(
        method_name,
        variable_output=variable_output,
        count_type=count_type,
        error_negative=error_negative,
        error_sentinel=error_sentinel,
        error_on_empty=error_on_empty,
        varargs=varargs,
        manual_stub=manual_stub,
        codec=codec,
        # gh-2559: the second shape whose return is a count -- a scalar
        # method filling a caller's `out=` array -- and the results that
        # replace that return, so a sentinel on one is read by nobody.
        writes_out=any(
            T.param_writable(p) and str(p.get("type", "")).endswith("[]")
            for p in _params_as_dicts(params)
        ),
        return_type=return_type,
        result_shape=next(
            (
                flag
                for flag, on in (
                    ("--borrow", borrow),
                    ("--single", single),
                    ("--result-field", result_fields),
                    ("--status-return", status_return),
                    ("--multi-output", multi_output),
                    ("--out-type", out_type),
                )
                if on
            ),
            "",
        ),
    )
    if _count_why:
        raise _report.Refusal(_count_why)
    # gh-1064: a record declaration jm cannot generate from was accepted
    # silently and emitted C that does not compile -- the binding built from
    # the shape, the prototype from the return type, and nothing comparing
    # them. Still before any file is written.
    #
    # Deliberately AFTER the `--error-negative` gate above: that declaration
    # is refused for a more specific reason (there is no single int for the
    # negative test to read), and the message a reader gets should be the one
    # about the flag they passed rather than the one about the shape it
    # implies.
    _shape_err = _record.validate_record_shape(
        "method",
        method_name,
        return_type,
        result_fields,
        record_dtype=record_dtype,
        variable_output=variable_output,
        single=single,
    )
    if _shape_err:
        print(f"error: {_shape_err}", file=sys.stderr)
        sys.exit(1)
    # gh-823 Ask D: `error` / `error_message` are refused rather than
    # silently ignored on a method with no way to raise. Which keys are a
    # way to raise is `method_raises`'s one answer (gh-2498).
    _raises_somehow = method_raises(
        {
            "error_negative": error_negative,
            "status_return": status_return,
            "error_on_empty": error_on_empty,
            "error_sentinel": error_sentinel,
            "short_count": short_count,
        }
    )
    if error and not _raises_somehow:
        print(
            "error: --error names the exception a failing return raises, so "
            "it needs\n--error-negative, status_return, error_on_empty, "
            "error_sentinel or short_count as well.",
            file=sys.stderr,
        )
        sys.exit(1)
    if error_message and not _raises_somehow:
        print(
            "error: --error-message is the text a failing return raises with, "
            "so it\nneeds --error-negative, status_return, error_on_empty, "
            "error_sentinel or short_count as well.",
            file=sys.stderr,
        )
        sys.exit(1)
    # gh-2574: `why` is read only where the binding raises; the manifest's
    # load refuses the same declaration (`_config._method_why_errors`),
    # this the CLI's, before anything is written.
    # gh-2584: `status_out` likewise, from the same declaration.
    _decl = {
        "why": why,
        "status_out": status_out,
        "error_negative": error_negative,
        "status_return": status_return,
        "error_on_empty": error_on_empty,
        "error_sentinel": error_sentinel,
        "short_count": short_count,
        "error": error,
        "error_errno": error_errno,
        "error_filename": error_filename,
        "why_fn": why_fn,
        # what `short_count` is refused beside, and the count and input it
        # compares (gh-3207)
        "arg_type": arg_type,
        "return_type": return_type,
        "params": _params_as_dicts(params),
        "variable_output": variable_output,
        "batch": batch,
        "varargs": varargs,
        "manual_stub": manual_stub,
        "codec": codec,
        "single": single,
        "result_fields": result_fields or [],
        "multi_output": multi_output,
        "out_type": out_type or "",
        "borrow": borrow,
        "none_on_empty": none_on_empty,
        "status_fn": status_fn,
        "status_errors": status_errors or [],
    }
    _names = [str(p.get("name", "")) for p in _params_as_dicts(params)]
    _why_err = [
        err
        for check in (
            method_errno_errors,
            method_short_count_errors,
            method_status_out_errors,
            method_why_errors,
        )
        for err in check(
            f"method '{object_name}.{method_name}'", _decl, _names
        )
    ]
    if _why_err:
        raise _report.Refusal(_why_err[0])
    # gh-805 §A2: `fn` is spliced verbatim into the generated C, so a
    # non-identifier produces a file that does not compile. Deliberately not
    # the gh-625 name predicate, though gh-784's `isascii()` term has since
    # narrowed the two to within one case of each other (`valid_identifier`
    # rejects a name of only underscores; C does not). They answer different
    # questions and only look alike: `valid_identifier` governs names *jm*
    # writes into its own artifacts, while `--fn` names a symbol the AUTHOR
    # already has, which must match C's rule exactly because jm is not
    # generating it — it is calling it. The earlier note here justified the
    # split by claiming jm names are lowercase; they never were, which is the
    # whole of gh-784's first half.
    if fn and not _C_IDENTIFIER.fullmatch(fn):
        print(
            f"error: --fn {fn!r} is not a C identifier. It is emitted "
            "verbatim as the\nfunction jm calls, so it must match "
            "[A-Za-z_][A-Za-z0-9_]*.",
            file=sys.stderr,
        )
        sys.exit(1)
    if error and error not in C.ERROR_CATEGORIES:
        print(
            f"error: --error {error!r} is not a known exception category.\n"
            f"Choose one of: {', '.join(sorted(C.ERROR_CATEGORIES))}.",
            file=sys.stderr,
        )
        sys.exit(1)
    cfg_path = root / C.FILENAME
    if not cfg_path.exists():
        print(
            f"error: no {C.FILENAME} found in {root}.\nRun 'just-makeit new' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    cfg = C.load(root)
    # gh-1591: the C symbol stem every derived name below starts with --
    # resolved once, from the project that owns the object.
    csym = CSYM.stem(cfg, object_name)

    # gh-1404: a declared SCALAR element's name stands for its width, so it
    # is substituted here, ONCE, before anything reads a type. Everything
    # below then sees an ordinary C type and needed no change -- the
    # alternative was teaching `_CTYPE_META`, the prototype builder, the
    # stub writers and the binding each to recognise a name.
    #
    # The DECLARED spelling is kept for the manifest entry: storing the
    # resolved width there would write the element out N times again, which
    # is the restatement the declaration exists to remove.
    _elem_records = C.records(cfg, object_name)
    declared_arg_type = arg_type
    declared_return_type = return_type
    # Deliberately NOT the params: a param dict here is the same object that
    # reaches `method_entry`, so resolving one in place would write the
    # width back into the manifest -- the restatement this removes. An
    # ARRAY param naming an element is gh-1413, filed rather than half-done.
    arg_type = _record.resolve_element(arg_type, _elem_records)
    return_type = _record.resolve_element(return_type, _elem_records)

    # gh-1885: an array-result method (variable-output or batch) with no
    # output element -- a `void` return and nothing else naming one -- was
    # persisted and then crashed the render, and so every later command
    # that read the manifest. Asked here, before anything is written, for
    # the CLI, `jm object --variable-output` and `apply`'s replay alike.
    # After the record-shape gate, whose message about `--result-field` is
    # the more specific one. gh-2261: and after the element is resolved, so
    # a batch return naming a declared scalar element is its C type, and
    # one naming a record struct -- which has no scalar dtype -- is refused
    # rather than met by the render as a `KeyError`.
    _element_why = _outbuf.element_why_not(
        f"method '{object_name}.{method_name}'",
        variable_output=variable_output,
        batch=batch,
        record_dtype=record_dtype,
        borrow=borrow,
        out_type=out_type or "",
        return_type=return_type,
    )
    if _element_why:
        raise _report.Refusal(_element_why)

    # Resolve which component this belongs to
    # gh-963: the manifest already records which module owns this object,
    # so `--module` is a confirmation rather than the only way jm can know.
    # Without this the branch below fell through to the standalone path on a
    # module-owned object: the verb wrote the C stub, never touched the
    # module's binding fragment, printed `Done!`, and left a project that
    # compiles and imports with the member missing from the class.
    module = C.resolve_module(cfg, object_name, module)

    all_comps = C.components(cfg)
    if module:
        mod_objs = C.module_objects(cfg, module)
        if object_name not in mod_objs:
            print(
                f"error: object '{object_name}' not found in module '{module}'.",
                file=sys.stderr,
            )
            sys.exit(1)
    elif object_name not in all_comps:
        print(
            f"error: object '{object_name}' not found. Available: {all_comps}",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-2116: before anything is written. `apply` writes nothing of
    # a `no_generate` module, so a member declared there would reach
    # none of its files; the verb rewrote them instead.
    from . import _regenerate

    _regenerate.refuse_hand_written_member(
        cfg, module, f"add method '{method_name}' to '{object_name}'"
    )

    pkg = C.project_name(cfg)

    # gh-504: --view retargets the method onto a VIEW of the object. Views are
    # module-only.
    view_entry = None
    if view:
        if not module:
            print(
                f"error: object '{object_name}' is standalone, so it cannot have a\n"
                "  view — views are a module-object feature (gh-504). "
                "Move the object into a\n  module, or drop --view.",
                file=sys.stderr,
            )
            sys.exit(1)
        view_entry = C._find_view(cfg, object_name, view)
        if view_entry is None:
            print(
                f"error: no view '{view}' on object '{object_name}'. Create it "
                f"first with 'just-makeit view {object_name} {view} --module "
                f"{module} --create-fn <fn>'.",
                file=sys.stderr,
            )
            sys.exit(1)
        if method_name in C.view_exclude_methods(view_entry):
            print(
                f"error: method '{method_name}' is both excluded and added on "
                f"view '{view}' — that is contradictory. Drop it from "
                f"--exclude-method, or don't add it.",
                file=sys.stderr,
            )
            sys.exit(1)
        # A view method whose name matches a PARENT method overrides it, and
        # there are two kinds (gh-504, then gh-1012):
        #
        #   doc-only  — the view's wrapper calls the shared <comp>_<method>
        #               symbol, so the signature MUST stay the parent's. Copy
        #               the parent entry and swap the doc; no C to scaffold.
        #   signature — the view binds a DIFFERENT C symbol under the same
        #               Python name, so it may take a different `arg_type`.
        #               That is the ordinary ADD path with a colliding name,
        #               and it falls through to it below.
        #
        # `fn` is what separates them, and not as a convenience: the parent's
        # symbol has the parent's prototype, so a different signature is only
        # callable through a different symbol. Declaring one IS declaring the
        # other. Until gh-1012 the second kind was accepted and silently
        # discarded — `entry = dict(parent)` kept every signature key of the
        # parent's, so a declared `arg_type` reached neither face (gh-1011).
        parent_names = {m["name"] for m in C.methods(cfg, object_name)}
        if method_name in parent_names:
            parent = next(
                m
                for m in C.methods(cfg, object_name)
                if m["name"] == method_name
            )
            if method_name in {m["name"] for m in C.view_methods(view_entry)}:
                print(
                    f"error: view '{view}' already overrides method "
                    f"'{method_name}'.",
                    file=sys.stderr,
                )
                sys.exit(1)
            parent_symbol = C.method_c_symbol(
                CSYM.stem(cfg, object_name), parent
            )
            if fn:
                # gh-1012: a signature override. Refuse a symbol that is the
                # parent's — it would compile as a redefinition with a
                # conflicting prototype, which is the failure the doc-only
                # rule existed to prevent and is worth naming here rather
                # than letting the C compiler report it.
                if fn == parent_symbol:
                    print(
                        f"error: view '{view}' overrides method "
                        f"'{method_name}' with fn '{fn}', which is the "
                        f"symbol the parent already binds.\n"
                        f"  A signature override needs its OWN C function — "
                        f"give --fn a different name, or drop it for a "
                        f"doc-only override.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                # NB the view's fragment already carries a wrapper for this
                # name — the one it inherited from the parent. Regenerating it
                # is handled where every path meets (`_regenerate_module_now`
                # derives it from the manifest), not threaded from here: this
                # command is only one of the ways the override arrives, and
                # `apply` needs the same answer.
                #
                # fall through to the ADD path: it scaffolds the stub into the
                # shared core and binds `fn` under this Python name.
            else:
                differing = _signature_differences(
                    parent,
                    declared,
                    arg_type=arg_type,
                    return_type=return_type,
                    variable_output=variable_output,
                    multi_output=multi_output,
                    params=params,
                    out_type=out_type,
                    out_divisor=out_divisor,
                    batch=batch,
                    none_on_empty=none_on_empty,
                    error_on_empty=error_on_empty,
                    count_type=count_type,
                    error_sentinel=error_sentinel,
                    short_count=short_count,
                    error_errno=error_errno,
                    error_filename=error_filename,
                    why_fn=why_fn,
                    result_fields=result_fields,
                    max_results=max_results,
                    single=single,
                    record_name=record_name,
                    record_module=record_module,
                    record_dtype=record_dtype,
                    consumed_fn=consumed_fn,
                    consumed_exact=consumed_exact,
                    py_return_type=py_return_type,
                    max_out=max_out,
                    varargs=varargs,
                    manual_stub=manual_stub,
                    pass_capacity=pass_capacity,
                    exact_max_out=exact_max_out,
                    count_default=count_default,
                    count_name=count_name,
                    no_count=no_count,
                    nogil=nogil,
                    status_return=status_return,
                    error_negative=error_negative,
                    error=error,
                    # gh-2498: the message is binding text, not the C
                    # call, so a view may say it its own way.
                    codec=codec,
                    sink_fn=sink_fn,
                )
                if differing:
                    # gh-1011: this used to be accepted and ignored.
                    print(
                        f"error: view '{view}' redeclares parent method "
                        f"'{method_name}' with a different "
                        f"{', '.join(differing)}.\n"
                        f"  Without --fn the view calls the parent's "
                        f"{parent_symbol}, which has the parent's signature, "
                        f"so this could only be ignored.\n"
                        f"  Pass --fn <symbol> to bind its own C function "
                        f"(gh-1012), or drop the differing key(s) for a "
                        f"doc-only override.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                if impl_body is not None and not from_apply:
                    _refuse_impl(
                        f"a doc-only override calls the parent's "
                        f"{parent_symbol}()"
                    )
                entry = dict(parent)
                entry["doc"] = doc
                if error_message:
                    entry["error_message"] = error_message
                C.add_view_method(cfg, object_name, view, entry)
                C.save(root, cfg)
                print(f"  update  {cfg_path}")
                _regenerate_module(root, cfg, module, pkg)
                print()
                print(
                    f"Done!  View '{view}' overrides the doc of "
                    f"'{method_name}' (shares the parent's {parent_symbol})."
                )
                return

    # Check for duplicate method name. For a view ADD, dup-check against the
    # view's own methods (the object's shared method of the same name would be
    # a doc-override, handled above).
    if view_entry is not None:
        existing = [m["name"] for m in C.view_methods(view_entry)]
        target = f"view '{view}'"
    else:
        existing = [m["name"] for m in C.methods(cfg, object_name)]
        target = f"'{object_name}'"
    if method_name in existing:
        print(
            f"error: method '{method_name}' already exists on {target}.",
            file=sys.stderr,
        )
        sys.exit(1)
    # gh-1997: a `[[<obj>.extra_methods]]` row already registers a function
    # the author wrote under this name, so a generated wrapper would be a
    # second row for one member. A `manual_stub` emits no row, which is the
    # one entry that can stand beside it (`_extramethods.manifest_errors`).
    if (
        view_entry is None
        and not manual_stub
        and method_name
        in {r.get("name") for r in C.extra_methods(cfg, object_name)}
    ):
        print(
            f"error: method '{method_name}' is already a hand-written method"
            f" on {target}: [[{object_name}.extra_methods]] registers it.\n"
            "  Drop that row, or rename the method.",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-996: the same question one step wider. The check above knows about
    # other *declared* methods; these are the names the object's own generated
    # code already puts on the class, where a method entry has no second
    # reading. Accepting one bound something other than what the manifest
    # asked for — a shadowed `__enter__`, a `_ext.c` that would not compile,
    # or in `create`'s case nothing at all — and said nothing.
    #
    # Refusal, not absorption, and here rather than at save time: this runs
    # before the command writes anything, so a refused name leaves no
    # half-made tree (the gh-910 reasoning, one command over). The six
    # built-ins gh-994 absorbs are not in this set — an entry naming `reset`
    # describes a member jm really does emit, which is the supported pattern.
    _reserved = reserved_python_members(cfg, object_name)
    if view_entry is None and method_name in _reserved:
        _holder, _hint = _reserved[method_name]
        print(
            f"error: method '{method_name}' is already provided by "
            f"{_holder} on {target}.\n"
            f"  Drop the entry or rename the method. {_hint}",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-2543: the C namespace beside that Python one. A property's
    # accessor (`get_<p>`, `set_<p>`, a buffer view's `<p>_status`, a
    # container's) is a C function of this object too; a method deriving
    # the same symbol rewrote its prototype and the build failed.
    # A view's method binds the object's core too (gh-504), so it is asked
    # under its view's name.
    _clash = CSYM.member_clashes(
        cfg,
        object_name,
        # gh-2680: with its capacity function, which may name another
        # member's C symbol -- refused here, before anything is written.
        add_method=(
            {"name": method_name, "fn": fn, "max_out_fn": max_out_fn},
            view or None,
        ),
    )
    if _clash:
        print("error: " + "\n".join(_clash), file=sys.stderr)
        sys.exit(1)
    _twice = member_name_errors(
        cfg,
        object_name,
        add_method=({"name": method_name, "fn": fn}, view or None),
    )
    if _twice:
        print("error: " + "\n".join(_twice), file=sys.stderr)
        sys.exit(1)

    # gh-1268: one extension module publishes one type object per public
    # name, so two records cannot claim one `record_name` with different
    # fields — `PyModule_AddObject` steals the reference it is given and the
    # second call would free the first type under a wrapper still pointing at
    # it. `_record.resolve` refuses that pairing wherever the C is assembled;
    # this is the same refusal one step earlier, for the same reason the
    # gh-996 block above gives — before this command writes anything.
    _conflict = _record.name_conflict(
        C.module_record_regs(cfg, module, object_name)
        + _record.registrations(
            [
                {
                    "name": method_name,
                    "single": single,
                    "record_name": record_name,
                    "return_type": return_type,
                    "result_fields": result_fields or [],
                }
            ],
            (view or C.class_name(cfg, object_name))
            or C.default_class_name(object_name),
        )
    )
    if _conflict:
        print(f"error: {_conflict}", file=sys.stderr)
        sys.exit(1)

    # gh-1407: `[[<obj>.records]]` is where a declared record's columns live,
    # so restating them on the method that reads it is refused rather than
    # ignored. Here rather than beside the other record gates above because
    # it is the first one that needs the manifest -- what is declared is a
    # property of the project, not of this command line.
    _declared_records = C.record_scope(cfg, object_name)
    # gh-2068: `--record-dtype` naming a SCALAR element wrote a prototype
    # over a type name no C type carries, and exited 0. `apply` replays the
    # manifest through here, so a hand-written row is refused by this same
    # call. First, because the columns check below would otherwise answer
    # with a message about columns a scalar does not have.
    _scalar_why = _record.record_dtype_why_not(
        f"method '{object_name}.{method_name}'",
        record_dtype,
        _declared_records,
    )
    if _scalar_why:
        raise _report.Refusal(_scalar_why)
    # gh-2204: the loader's refusal, asked before this command writes the
    # row it would refuse on the next load.
    _consumed_why = _record.consumed_fn_why_not(
        {
            "arg_type": arg_type,
            "result_fields": result_fields or [],
            "single": single,
            "variable_output": variable_output,
            "record_dtype": record_dtype,
            "borrow": borrow,
            "params": _params_as_dicts(params or []),
            "consumed_fn": consumed_fn,
            "consumed_exact": consumed_exact,
        },
        f"method '{object_name}.{method_name}'",
    )
    if _consumed_why:
        raise _report.Refusal(_consumed_why)
    _restated = _record.restated_columns(
        {
            "name": method_name,
            "record_dtype": record_dtype,
            "single": single,
            "return_type": return_type,
            "result_fields": _stated_fields,
        },
        _declared_records,
    )
    if _restated:
        print(f"error: {_restated}", file=sys.stderr)
        sys.exit(1)
    # The columns have to come from somewhere: the declaration, or this
    # command line. gh-1407 moved this down from the flag gates above so the
    # first source can count; before that, `--record-dtype` always had to
    # restate what `[[<obj>.records]]` already said.
    if (
        record_dtype
        and not result_fields
        and not _record.declared(_declared_records, record_dtype)
    ):
        print(
            f"error: --record-dtype {record_dtype} needs at least one "
            "--result-field\n"
            "to build the numpy dtype from -- the struct's members are "
            "what become\n"
            "the dtype's columns. Or declare it once for both directions:\n"
            f"  just-makeit record {object_name} {record_dtype} "
            "--field <name>:<type> ...",
            file=sys.stderr,
        )
        sys.exit(1)

    print(
        f"just-makeit: adding method '{method_name}' to {target}"
        + (f" in module '{module}'" if module else "")
    )
    print()

    result_fields = result_fields or []
    params = _params_as_dicts(params)

    # gh-2202 / gh-2250 / gh-2313: a key only some shapes read, on a shape
    # that does not -- refused here, below the normalisation (the input side
    # asks whether a param is an array the caller writes), for `jm method`
    # and `apply` alike, before anything is written.
    _shape_why = shape_keys_why_not(
        f"{object_name}.{method_name}",
        {
            **{k: _args[k] for k in _SIGNATURE_COERCIONS},
            "name": method_name,
            "params": params,
            "result_fields": result_fields,
        },
    )
    if _shape_why:
        raise _report.Refusal(_shape_why)

    # gh-1312: a borrow's refusals live in `_borrow.why_not` so every face
    # asks one place and the reason reaches the author as prose rather than
    # as a C compile error several generated files away.
    _borrow_why = _borrow.why_not(
        {
            "name": method_name,
            "borrow": borrow,
            "borrow_count": borrow_count,
            "variable_output": variable_output,
            "out_type": out_type,
            # gh-1426 C: the normalised dicts. What fixed `{n}` was moving
            # this refusal BELOW the normalisation above -- before it, the
            # params were still CLI tuples and `as_named_tables` reduced
            # them to names alone (it drops the rest by design, since the
            # extra slots differ per payload), so a message slot had no type
            # to pick a conversion from. Passing them straight is the
            # clearer spelling of what is now the same value, not a second
            # fix: `as_named_tables` is a no-op on dicts.
            "params": params,
            # gh-1418: the status table is refused from the same place, so
            # the CLI, `apply` and a replayed script all reject the same
            # declarations -- the divergence this issue is a catalogue of.
            "status_fn": status_fn,
            "status_errors": status_errors or [],
            # gh-2470: a returned status is the other thing a row can match.
            "status_return": status_return,
            # gh-2584: and a refused count's cause, under `status_out`.
            "status_out": status_out,
        },
        # gh-1426 C: the message slots resolve against THIS object's
        # params and properties, so the refusal moved to just after
        # `cfg` is in hand rather than splitting into a second pass.
        object_name,
        C.properties(cfg, object_name),
    )
    if _borrow_why:
        print(f"error: {_borrow_why}", file=sys.stderr)
        sys.exit(1)
    # gh-1951: `--impl` where jm writes no body at all.
    if impl_body is not None and not from_apply:
        _unwritten = C.impl_unwritten_why(
            {"manual_stub": manual_stub, "codec": codec}
        )
        if _unwritten:
            _refuse_impl(_unwritten)
    # gh-1426 A: the release's own refusal. Asked with the object's OTHER
    # methods, because `releases` names them -- the check the list-of-names
    # spelling exists to make possible.
    _release_why = _borrow.why_not_release(
        {
            "name": method_name,
            "releases": releases or [],
            "release_count": release_count,
            "params": params,
        },
        C.methods(cfg, object_name),
    )
    if _release_why:
        print(f"error: {_release_why}", file=sys.stderr)
        sys.exit(1)

    # gh-994: asked ONCE, BEFORE this command writes anything.
    #
    # The ordering is the whole correctness argument. Computed lazily at each
    # use, the header check runs *after* `_append_to_core_c` has written this
    # method's own stub — so every method sees its own definition, concludes
    # it is already provided, and skips its prototype. Measured: 78 tests red
    # with `implicit declaration of nco_steps_ovf`, which is jm emitting a
    # call to a function it just decided not to declare.
    _c_fn = C.method_c_symbol(csym, {"name": method_name, "fn": fn})
    # gh-2680: the capacity function, and -- for an AUTHORED one only --
    # whether the tree already has it, asked here for the same reason.
    _mo_entry = {"name": method_name, "fn": fn, "max_out_fn": max_out_fn}
    _mo_fn = C.method_max_out_symbol(csym, _mo_entry)
    _mo_provided = bool(max_out_fn) and _tree_has_symbol(
        root, object_name, cfg, _mo_fn
    )
    _provided_by = already_provides(
        root,
        object_name,
        _c_fn,
        builtin_method_names(
            C.state_vars(cfg, object_name),
            no_step=C.is_no_step(cfg, object_name),
            no_reset=C.is_no_reset(cfg, object_name),
        ),
    )
    # A method that *replaces* a built-in — a `reset(start)`, or the
    # variable-output `steps` doppler declares on most of its objects — takes
    # the symbol, so the built-in's now-orphaned body comes out of `_core.c`
    # first. Only while that body is still jm's untouched scaffold; otherwise
    # this warns and the built-in keeps the symbol.
    _withdrew_builtin = False
    if _provided_by and not (manual_stub or codec or varargs):
        _withdrawn, _warn = withdraw_overridden_builtin(
            root,
            cfg,
            pkg,
            object_name,
            {
                "name": method_name,
                "arg_type": arg_type,
                "return_type": return_type,
                "variable_output": variable_output,
                "multi_output": multi_output,
                "params": params,
                "out_type": out_type,
                "pass_capacity": pass_capacity,
                "batch": batch,
                "result_fields": result_fields,
                "single": single,
                "record_dtype": record_dtype,
                "fn": fn,
            },
        )
        if _withdrawn:
            _provided_by = ""
            _withdrew_builtin = True
        # Either way: a body kept, or -- gh-1937 -- a withdrawal whose C
        # test the author has made their own and still calls the built-in.
        if _warn:
            _report.warn(_warn)

    # 1. Write C stub: either append to _core.c or write sacred binding file
    # gh-1321: ...or into the HEADER, for a header-only component, which has
    # no `_core.c` at all. Read from the manifest rather than probing for the
    # file: an absent `_core.c` is also what a half-written tree looks like,
    # and the manifest is what every other face asks.
    _hdr_only = C.is_header_only(C.load(root), object_name)
    core_c = INC.src_path(root, object_name, cfg) / f"{object_name}_core.c"
    # gh-1951: an authored `fn` the component already defines -- existing C
    # being adopted, or one function two methods share -- is called, never
    # defined again. Asked after the withdrawal above, which removes a
    # built-in's body so that this method's can take its name, and before
    # this command writes any C of its own.
    # `apply` replays into a scratch tree, which holds none of the author's
    # own sources. A file this command writes that their tree lacks is
    # copied there, so their definitions count for it. One they have is not:
    # the replay is then the reference `apply` and `status` compare theirs
    # with, and must hold what jm writes.
    _src = INC.src_path(root, object_name, cfg)
    if varargs:
        _dest = _src / C.varargs_core_c(object_name, method_name)
    elif _hdr_only:
        _dest = INC.core_h(root, object_name, cfg)
    else:
        _dest = core_c
    _trees = [root]
    if author_root and not (author_root / _dest.relative_to(root)).exists():
        _trees.append(author_root)

    def _defined(sym: str) -> bool:
        return any(tree_defines(t, object_name, sym) for t in _trees)

    _fn_defined = bool(fn) and _defined(_c_fn)
    # Its derived capacity function likewise; a named one is `_mo_provided`.
    _mo_defined = _mo_provided or (bool(fn) and _defined(_mo_fn))
    # gh-1951: an `--impl` body with no definition to go into was dropped
    # without a word. `apply` is not refused: a manifest's `impl` is the
    # first body of a function jm writes, and here the author has theirs.
    if impl_body is not None and not from_apply:
        if _fn_defined:
            _refuse_impl(f"{_c_fn}() is already defined")
        elif _provided_by:
            _refuse_impl(f"{_provided_by}, as {_c_fn}()")
    if manual_stub or codec:
        # manual_stub (gh-428): the C binding already exists, hand-written,
        # inside the user's already-sacred _ext_<obj>_extra.c fragment -- jm
        # never created it and must declare nothing for it (unlike varargs,
        # which owns and creates a fresh <comp>_<name>_core.c stub file).
        # codec (gh-554): a codec-pack method has no core fn at all — jm
        # generates the whole binding in the ext and calls an external sink_fn,
        # so there is likewise no _core.c stub / _core.h prototype to write.
        pass
    elif varargs:
        # Varargs methods live in a sacred per-method file compiled into the
        # Python extension DSO (not the pure-C OBJECT lib) so they can use
        # Python.h.  No _core.c or _core.h changes needed.
        binding_c = INC.src_path(root, object_name, cfg) / C.varargs_core_c(
            object_name, method_name
        )
        _write_varargs_core_c(
            binding_c,
            object_name,
            method_name,
            c_fn=_c_fn,
            csym=csym,
            defined=_fn_defined,
            body=impl_body,
        )
    else:
        if result_fields and single:
            # gh-244: return one record by value (no results[] buffer).
            stub = _methods_c_stub_result_single(
                object_name,
                method_name,
                arg_type,
                return_type,
                params=params,
                c_fn=fn,
                csym=csym,
            )
        elif result_fields and not _record.is_record_array(
            variable_output, record_dtype, borrow
        ):
            stub = _methods_c_stub_result_fields(
                object_name,
                method_name,
                arg_type,
                return_type,
                max_results,
                params=params,
                c_fn=fn,
                csym=csym,
            )
        elif variable_output:
            stub = _methods_c_stub_variable(
                object_name,
                method_name,
                arg_type,
                return_type,
                multi_output,
                params=params,
                # gh-788: the record struct IS the output element, so it
                # reaches the stub the same way `out_type` does — one
                # substitution, and the `dp_tlm_rec_t *out` parameter, the
                # `(void)out;` suppression and the binding's cast all agree
                # because they are all derived from it.
                out_type=record_dtype or out_type,
                max_out=max_out,
                pass_capacity=pass_capacity,
                c_fn=fn,
                csym=csym,
                count_type=count_type or DEFAULT_COUNT_TYPE,
                error_sentinel=error_sentinel,
                no_count=no_count,
                max_out_fn=max_out_fn,
                max_out_args=max_out_args,
            )
            # gh-2680: an authored capacity function the tree already
            # defines is the author's, like an authored `fn`: jm calls it
            # and writes no second definition of it.
            if _mo_defined:
                stub = _drop_definition(stub, _mo_fn)
        else:
            stub = _methods_c_stub_fixed(
                object_name,
                method_name,
                arg_type,
                return_type,
                multi_output,
                # The full dicts, not a (name, type) projection: `default`
                # is a binding concern the expansion ignores (gh-240), but
                # `out` is a C one -- it drops the `const` (gh-1491).
                params,
                out_type,
                batch=batch,
                borrow=borrow,
                record_dtype=record_dtype,
                c_fn=fn,
                csym=csym,
                error_sentinel=error_sentinel,
                short_count=short_count_input(_decl) if short_count else "",
            )
        if _fn_defined:
            # gh-1951: the kernel is there already; what is left of the
            # stub is a capacity function nothing defines yet, or nothing.
            print(f"  skip    {_c_fn}() — already defined")
            stub = _drop_definition(stub, _c_fn) if variable_output else ""
        elif why or status_out:
            # gh-2574: the definition takes what the prototype declares.
            stub = why_stub(stub, _c_fn, why=why, status_out=status_out)
        if impl_body is not None and not _fn_defined:
            from . import _impl as I

            body = impl_body
            if not ends_in_return(body):
                # gh-2248: the shape's own neutral return, for every shape
                # the dispatch above picks, unless the body already ends in
                # one; it was `n` for variable_output alone, nothing for the
                # rest, and nothing after an early `return` either.
                _ret = impl_default_return(
                    return_type=return_type,
                    record_list=bool(
                        result_fields
                        and not single
                        and not _record.is_record_array(
                            variable_output, record_dtype, borrow
                        )
                    ),
                    variable_output=bool(variable_output),
                    arg_type=arg_type,
                    params=params,
                    no_count=bool(no_count),
                    count_type=count_type,
                    batch=bool(batch),
                    borrow=bool(borrow),
                    max_out_fn=_mo_fn,
                    max_out_args=max_out_args,
                )
                if _ret:
                    body = body.rstrip("\n") + "\n" + _ret
            stub = I.inject_body_into_stub(stub, body)
        # gh-994: `fn` overrides the symbol; unset it derives the same way
        # every stub emitter above does.
        # gh-1321: a header-only component has no `_core.c` -- this opened
        # it unconditionally and crashed. `append_component_body` is the one
        # place that knows where a body goes; the prototype is suppressed
        # below, because a non-static declaration ahead of the `static inline`
        # definition does not compile.
        if not stub.strip():
            pass
        elif _hdr_only:
            if _c_fn and _provided_by:
                print(f"  skip    {_c_fn}() — {_provided_by}")
            else:
                _init.append_component_body(
                    root, object_name, stub, header_only=True
                )
        else:
            _append_to_core_c(core_c, stub, _c_fn, _provided_by)

    # The method's public prototype, injected surgically into _core.h below
    # (one or two lines; variable-output methods declare a sibling _max_out).
    # Varargs methods have no typed C prototype — their binding is Python-aware
    # and lives in the sacred binding .c file, not _core.h.
    proto_lines: list[str] = []
    # gh-1321: NO `not _hdr_only` here, deliberately. For a header-only
    # component the `static inline` definition written above is also the
    # declaration, and a non-static prototype beside it would be `static
    # declaration of 'f' follows non-static declaration` -- but measured, no
    # prototype lands: `_inject_decls_into_core_h` already skips a symbol the
    # header defines, and the standalone path re-renders from the manifest.
    # A guard here was added, could not be sabotaged into failing on either
    # shape, and was removed. What pins the outcome is
    # `test_the_prototype_is_suppressed`, which counts declarations in the
    # header over both shapes -- so if that injector ever stops skipping, the
    # suite says so rather than this line silently carrying the weight.
    if not varargs and not manual_stub and not codec:
        proto_lines = _build_method_prototype(
            object_name,
            method_name,
            arg_type,
            return_type,
            variable_output,
            multi_output,
            params,
            out_type,
            pass_capacity=pass_capacity,
            batch=batch,
            result_fields=result_fields,
            single=single,
            record_dtype=record_dtype,
            borrow=borrow,
            c_fn=fn,
            csym=csym,
            count_type=count_type or DEFAULT_COUNT_TYPE,
            no_count=no_count,
            max_out_fn=max_out_fn,
            max_out_args=max_out_args,
            why=why,
            status_out=status_out,
        ).split("\n")

    # gh-666: a newly injected prototype gets jm's prose-free doc skeleton, so
    # the author writes prose and never structure. The sibling `_max_out`
    # declaration a variable_output method emits is jm's own bookkeeping, not
    # a surface anyone documents, so only the method itself is mapped.
    # gh-805 §A2: the skeleton is stamped above the symbol actually
    # declared, so an `fn`-overridden method gets one too.
    _doc_members = {_c_fn: method_name}
    # For variable_output methods the generated 4-arg declaration would
    # clobber a user-written declaration with a different arity (e.g. a
    # 5-arg version that passes capacity).  Preserve the existing decl and
    # warn instead.
    # Preserving an existing declaration is an *interactive* safety net (the
    # user may have hand-edited the header). During `jm apply` replay the
    # manifest is authoritative and the object is rebuilt from scratch, so the
    # pre-existing decl is jm's own scaffolded default — never preserve it, or
    # a redefinition (e.g. a builtin steps() promoted to a variable_output
    # method) would be skipped instead of replaced (gh-137).
    #
    # gh-994 adds the third case the net must stand down for: a built-in whose
    # body jm has just WITHDRAWN from `_core.c` above. Its declaration is no
    # longer a signature to preserve — it describes a function that no longer
    # exists, and leaving it would be the header half of the duplicate-symbol
    # bug rather than a safeguard against it.
    _vo_skip: frozenset[str] = frozenset()
    if (
        variable_output
        and not pass_capacity
        and not from_apply
        and not _withdrew_builtin
    ):
        # gh-1012: the symbol this method actually BINDS, which is `fn` when
        # declared. Deriving it from the name instead was invisible while
        # every `fn` was a name nothing else used — a signature override makes
        # `<obj>_<name>` collide by construction (that is what it is for), so
        # the net fired on the parent's declaration every time and advised
        # removing a capacity param that was never there.
        _vo_fn = C.method_c_symbol(
            CSYM.stem(cfg, object_name), {"name": method_name, "fn": fn}
        )
        _core_h_check = INC.core_h(root, object_name, cfg)
        if _core_h_check.exists():
            _h_text = _core_h_check.read_text(encoding="utf-8")
            import re as _re

            _pat = _re.compile(
                r"\b" + _re.escape(_vo_fn) + r"\s*\(", _re.MULTILINE
            )
            if _pat.search(_h_text):
                import sys as _sys

                print(
                    f"WARNING: '{_vo_fn}' is already declared in "
                    f"{_core_h_check.relative_to(root)}.\n"
                    f"  The generated 4-arg declaration will be skipped "
                    f"to preserve your existing signature.\n"
                    f"  jm expects: {_vo_fn}(state, in, n_in, out) "
                    f"— remove the capacity param if present.",
                    file=_sys.stderr,
                )
                _vo_skip = frozenset({_vo_fn})
    # gh-994, the header half of the same rule: jm must not declare a symbol a
    # built-in already declares, for the same reason it must not define one
    # twice. Skipping only the `_core.c` definition fixes `reset` and
    # `destroy` — whose built-in declaration already matches — and leaves
    # `step`, `steps`, `create` and the `get_`/`set_` accessors failing as
    # *conflicting types*, because `_inject_decls_into_core_h` would REPLACE
    # the built-in's prototype with the method's while the built-in's
    # definition, which jm just declined to overwrite, keeps the old one.
    #
    # Per SYMBOL, not per command: a variable-output method also declares a
    # sibling `<fn>_max_out`, which no built-in provides and which the
    # binding calls on every invocation. Suppressing the whole prototype
    # block took that with it and the extension stopped compiling (gh-607's
    # `steps` case, which is a collision and a variable-output method at
    # once).
    if _provided_by:
        _vo_skip = _vo_skip | {_c_fn}
    # gh-2680: an authored capacity function the header already declares
    # keeps its declaration as written -- its arity is the author's
    # contract (gh-761), and jm offers nothing new for a symbol it did not
    # derive.
    if _mo_provided:
        _vo_skip = _vo_skip | {_mo_fn}

    # 2. Update config  (was step 3)
    method_entry: dict = {
        "name": method_name,
        # gh-1404: the DECLARED spelling, which is the element's name when
        # one was referenced. Writing the resolved width here would restate
        # it per member, which is what `[[<obj>.records]]` exists to stop.
        "arg_type": declared_arg_type,
        "return_type": declared_return_type,
    }
    if doc:
        method_entry["doc"] = doc
    if codec:
        # gh-554: a codec-pack method — jm generates the whole binding from the
        # [codec.X] table and calls the external sink_fn; arg_type/return_type
        # above are inert placeholders (a codec method has neither).
        method_entry["codec"] = codec
        method_entry["sink_fn"] = sink_fn
    if strict:
        # gh-1426 B: refuse rather than coerce an array input.
        method_entry["strict"] = True
    if varargs:
        method_entry["varargs"] = True
    if manual_stub:
        method_entry["manual_stub"] = True
    if params:
        # Params were normalised to dicts on entry (gh-240 default carried
        # as a key; gh-432 capsule/header/out keys preserved verbatim).
        method_entry["params"] = [dict(p) for p in params]
    if variable_output:
        method_entry["variable_output"] = True
    if pass_capacity:
        method_entry["pass_capacity"] = True
    if exact_max_out:
        method_entry["exact_max_out"] = True
    if count_default:
        method_entry["count_default"] = count_default
    # gh-2233: written only when set, like the two count keys beside it.
    if no_count:
        method_entry["no_count"] = True
    # gh-2115: written only when set, so an existing manifest gains no key
    # and `jm status --check` sees no drift on a project that never asked
    # for a matrix result.
    if out_cols:
        method_entry["out_cols"] = out_cols
    # gh-2230: written only when set, like `out_cols` above.
    if short_out:
        method_entry["short_out"] = True
    # gh-1074: written only when set, like `count_default` beside it, so
    # an existing manifest gains no key and `jm status --check` sees no
    # drift on a project that never asked for the rename.
    if count_name:
        method_entry["count_name"] = count_name
    if nogil:
        method_entry["nogil"] = True
    if status_return:
        # gh-432: int return is a status code — binds -> None, ValueError
        # on non-zero.
        method_entry["status_return"] = True
    # gh-805 §A2/§B. Written only when set, so an existing manifest is
    # byte-identical and `jm status --check` stays quiet on every project
    # that does not use them.
    if fn:
        method_entry["fn"] = fn
    # gh-2680: likewise written only when set.
    if max_out_fn:
        method_entry["max_out_fn"] = max_out_fn
    if max_out_args:  # gh-3171
        method_entry["max_out_args"] = list(max_out_args)
    if error_negative:
        method_entry["error_negative"] = True
    # gh-2574: written only when set, like `error_negative` above.
    if why:
        method_entry["why"] = True
    # gh-2584: likewise.
    if status_out:
        method_entry["status_out"] = True
    if error:
        method_entry["error"] = error
    if error_message:
        method_entry["error_message"] = error_message
    if none_on_empty:
        method_entry["none_on_empty"] = True
    if error_on_empty:
        method_entry["error_on_empty"] = True
    # gh-2012: written only when they say something. `count_type = "size_t"`
    # is the default spelled out, so it is not written either: the manifest
    # of a method that never declared one stays byte-identical.
    if count_type and count_type != DEFAULT_COUNT_TYPE:
        method_entry["count_type"] = count_type
    if error_sentinel:
        method_entry["error_sentinel"] = error_sentinel
    if short_count:  # gh-3207
        method_entry["short_count"] = True
    if error_errno:  # gh-3208
        method_entry["error_errno"] = True
    if error_filename:
        method_entry["error_filename"] = error_filename
    if why_fn:
        method_entry["why_fn"] = why_fn
    if batch:
        method_entry["batch"] = True
    if multi_output:
        method_entry["multi_output"] = multi_output
    if out_type:
        method_entry["out_type"] = out_type
    if out_divisor != 1:
        method_entry["out_divisor"] = out_divisor
    if no_bench:
        method_entry["bench"] = False
    if _stated_fields:
        method_entry["result_fields"] = result_fields
        method_entry["max_results"] = max_results
    if single:
        method_entry["single"] = True
    if record_name:
        # gh-257: a chosen public name for the single-record structseq,
        # independent of the C return-type derivation.
        method_entry["record_name"] = record_name
    if record_module:
        # gh-261: module qualifier for the structseq's __module__, so a record's
        # repr matches the project's import path rather than the C component.
        method_entry["record_module"] = record_module
    if record_doc:
        # gh-646: the record type's own documentation — reaches PyStructSequence
        # _Desc.doc (so `help(ToneMetrics)` is not empty) and the record class's
        # .pyi docstring. Without it both faces fall back to the CPython-style
        # `ToneMetrics(enob, sfdr)` synopsis, never to nothing.
        method_entry["record_doc"] = record_doc
    if record_dtype:
        # gh-788: the POD C struct whose layout becomes the returned numpy
        # array's dtype. Paired with `result_fields`, which names its members.
        method_entry["record_dtype"] = record_dtype
    if consumed_fn:
        # gh-2204: written whenever declared; a shape that cannot honour it
        # was refused above rather than dropped here.
        method_entry["consumed_fn"] = consumed_fn
    if not consumed_exact:
        method_entry["consumed_exact"] = False
    if borrow:
        # gh-1312: the kernel lends a pointer into the state's own memory.
        # `borrow_count` is persisted only when it was DECLARED -- it is
        # defaulted from a sole param at read time, and writing the derived
        # value back would freeze a default the manifest deliberately leaves
        # implicit (the gh-999 carrier lesson).
        method_entry["borrow"] = True
        if borrow_count:
            method_entry["borrow_count"] = borrow_count
        if borrow_writeable:
            method_entry["borrow_writeable"] = True
    # gh-1418: written whenever declared, INDEPENDENTLY of `borrow` above --
    # the pair on a non-borrow is refused by `_borrow.why_not` rather than
    # silently dropped here, and dropping it at the writer is what would
    # make the refusal unreachable.
    if releases:
        # gh-1426 A: the borrows this method releases. `release_count` is
        # persisted only when DECLARED -- it is defaulted from a sole
        # param at read time, and writing the derived value back would
        # freeze a default the manifest leaves implicit, exactly as
        # `borrow_count` does above.
        method_entry["releases"] = [str(r) for r in releases]
        if release_count:
            method_entry["release_count"] = release_count
    if status_fn:
        method_entry["status_fn"] = status_fn
    if status_errors:
        method_entry["status_errors"] = C.as_named_tables(status_errors)
    if py_return_type:
        method_entry["py_return_type"] = py_return_type
    if max_out > 0:
        method_entry["max_out"] = max_out

    # gh-504: a view ADD stores the method on the view (its C stub still lands
    # in the shared core above, so the view's wrapper can call it); a normal
    # method stores on the object.
    if view_entry is not None:
        C.add_view_method(cfg, object_name, view, method_entry)
    else:
        C.add_method(cfg, object_name, method_entry)
    C.save(root, cfg)
    print(f"  update  {cfg_path}")

    # gh-1951: the wrapper a module fragment holds under this name is the
    # built-in's, withdrawn above with its body, so it is not preserved.
    if _withdrew_builtin:
        cfg.setdefault(object_name, {})["_reglue"] = (method_name, "")

    # 3. Regenerate ext.c (with updated method wrappers)
    # gh-1319: bound on BOTH paths. Assigned in one branch and read after the
    # join is an UnboundLocalError for every module object -- the same shape
    # as gh-1323's `dfn`, caught the same way, by the suite rather than by
    # reading.
    _rec_advice = ""
    # gh-2760: the struct a record result names -- the array element under
    # `record_dtype`, else the `--single` / `--result-field` return type.
    _record_result_type = record_dtype or (
        return_type if result_fields else ""
    )
    if module:
        _regenerate_module(root, cfg, module, pkg)
        # Surgically add the new method's declaration to the per-object
        # _core.h (needed for the module ext.c's #include) — no re-render,
        # no body splice.
        core_h_ = INC.core_h(root, object_name, cfg)
        _rec_advice = _record.record_type_note(
            root,
            core_h_,
            _record_result_type,
            _record.fields({"result_fields": result_fields}, {}),
        )
        if _inject_decls_into_core_h(
            core_h_,
            object_name,
            proto_lines,
            skip_names=_vo_skip,
            doc_members=_doc_members,
            family=C.core_family(cfg, object_name),
        ):
            print(f"  update  {core_h_}")
    else:
        # Standalone: regenerate _core.h (adds method_decls) + _ext.c

        # gh-486: one assembly chain. This was an inline copy of _glue's and
        # drifted the same way _remove's did — it never learned to rebuild
        # pyi_examples with the real package, so every `jm method` regenerated
        # the stub's doctest as `>>> from <<package>> import <<Component>>`
        # (the gh-481 bug, which only the _glue-backed paths got fixed).
        # Seed the header's create() Doxygen so the shared chain enriches the
        # class docstring from a hand-written @brief/@param instead of reverting
        # it to the generic stub on every `jm method` (see regenerate_standalone).
        # Read before the skeleton below is injected, and `apply` reads it
        # after: the same map, because a skeleton is jm's own and
        # `_load_doc_blocks` drops it -- under an `fn` too (gh-2071).
        from ._object import _load_doc_blocks

        cfg.setdefault(object_name, {})["_doc_blocks"] = _load_doc_blocks(
            root, object_name, cfg
        )
        ctx = _glue.component_ctx(cfg, object_name, pkg, root)

        # The only slot this command needs beyond the shared base:
        # extra_ext_sources is the space-prefixed list of varargs binding .c
        # files compiled into the Python DSO target (not the pure-C OBJECT
        # lib). make_methods_ctx already put varargs_binding_files in the ctx
        # — it is a list, so render() skips it as a non-str value.
        ctx["extra_ext_sources"] = "".join(
            f" {f}" for f in ctx.get("varargs_binding_files", [])
        )

        # gh-543: keep a hand-written extra wired through a method add.
        ctx["extra_include"] = standalone_extra_include(
            root, object_name, C.extra_methods(cfg, object_name)
        )

        def r(tmpl):
            return R.render(tmpl, ctx)

        # Surgically inject the new method's declaration into _core.h (sacred
        # struct + inline step() untouched); regenerate the glue (_ext.c, the
        # stub, and the component CMakeLists) from the manifest.
        core_h = INC.core_h(root, object_name, cfg)
        obj_src = INC.src_path(root, object_name, cfg)
        ext_c = obj_src / f"{object_name}_ext.c"
        obj_cmake = obj_src / "CMakeLists.txt"
        no_step = C.is_no_step(cfg, object_name)
        bench_c_tmpl = R.NO_STEP_BENCH_C if no_step else R.COMPONENT_BENCH_C
        # gh-1319: `record_dtype` names a type jm does not own. Say so HERE
        # rather than leaving the compiler to, three files away.
        _rec_advice = _record.record_type_note(
            root,
            core_h,
            _record_result_type,
            _record.fields({"result_fields": result_fields}, {}),
        )
        if _inject_decls_into_core_h(
            core_h,
            object_name,
            proto_lines,
            skip_names=_vo_skip,
            doc_members=_doc_members,
            family=C.core_family(cfg, object_name),
        ):
            print(f"  update  {core_h}")
        # gh-2843: the glue re-render asks what `_glue.regenerate_standalone`
        # asks; a file `status_allow` names is kept, as `apply` keeps it.
        if ext_c.exists() and not C.may_write_module_file(
            cfg, None, root, ext_c
        ):
            kept(ext_c)
        elif ext_c.exists():
            _textio.write_text(ext_c, r(R.COMPONENT_EXT_C))
            print(f"  update  {ext_c}")
        # gh-1987: the C benchmark is the AUTHOR's (`_createonly`), so the
        # verb leaves it alone, as `apply`, `jm remove` and every other
        # member verb do. Re-rendering it here discarded their edits; timing
        # the new method is theirs to add. The replay is the one exception,
        # for gh-137's reason: its tree is scratch, so the bench there is
        # jm's own scaffold, and re-rendering it is how a bench `apply`
        # materialises times the methods the manifest declares.
        if from_apply:
            _rerender_replay_bench(
                INC.native_path(root, "bench", object_name, cfg),
                r(bench_c_tmpl),
            )
        pyi_path = root / "src" / pkg / f"{object_name}.pyi"
        if pyi_path.exists() and not C.may_write_module_file(
            cfg, None, root, pyi_path
        ):
            kept(pyi_path)
        elif pyi_path.exists():
            old_pyi = pyi_path.read_text(encoding="utf-8")
            new_pyi = R.render_component_pyi(ctx)
            # gh-428: preserve any manual_stub method's hand-written text
            # across the otherwise-blind regen above.
            _textio.write_text(
                pyi_path,
                S._splice_manual_stub_bodies(
                    cfg, old_pyi, new_pyi, path=pyi_path
                ),
            )
            print(f"  update  {pyi_path}")
        # gh-1404: the element contract, refreshed here for the same reason
        # the `.pyi` above is -- declaring the second face of a pair is what
        # brings the contract into existence, and waiting for an `apply` to
        # write it would mean the CLI and the manifest path disagree about
        # what the project contains. The gh-949 dead-rule gate found this:
        # its fixture drives the private API and never applies, so the file
        # was simply absent from every tree it measured. A module object
        # gets it from `_regenerate_module`, in the branch above (gh-1984).
        from . import _invariants

        _invariants.sync(root, cfg, object_name, pkg)
        # Surgical splice: when a varargs binding file was just added,
        # insert it into the Python3_add_library line in CMakeLists.txt.
        # Only varargs methods change the build-system source list; normal
        # methods have no effect on CMakeLists.
        if (
            varargs
            and obj_cmake.exists()
            and not C.may_write_module_file(cfg, None, root, obj_cmake)
        ):
            kept(obj_cmake)
        elif varargs and obj_cmake.exists():
            _splice_varargs_source(
                obj_cmake,
                object_name,
                C.varargs_core_c(object_name, method_name),
            )

    print()
    if manual_stub:
        print(
            f"Done!  Hand-write {method_name}()'s signature/docstring "
            f"in the .pyi placeholder — jm emits no C-side code for it."
        )
    elif varargs and not _fn_defined:
        print(
            f"Done!  Implement {_c_fn}()"
            f" in {C.varargs_core_c(object_name, method_name)}"
        )
    else:
        # gh-805 §A2: name the symbol actually written. Pointing the author at
        # a function the file does not contain is a small lie that costs a
        # grep on the one path where the two names differ.
        # gh-1321: name the file the body was actually written into. For a
        # header-only component that is the HEADER -- `core_c` does not exist,
        # and pointing at it sent the author somewhere that cannot work.
        _where = f"{object_name}_core.h" if _hdr_only else core_c.name
        if _fn_defined:
            print(
                f"Done!  {method_name}() calls {_c_fn}(), which is already "
                "defined."
            )
        else:
            print(f"Done!  Implement {_c_fn}() in {_where}")
        if consumed_fn:
            # gh-2204: jm calls it and declares nothing, like `status_fn`.
            print(
                f"       and declare size_t {consumed_fn}"
                f"(const {csym}_state_t *state) in {object_name}_core.h:\n"
                "       the input the last call took. The binding "
                + (
                    "raises RuntimeError when any is left."
                    if variable_output
                    else "offers the rest until none is left."
                )
            )
        # gh-1319: printed AFTER the Done! line so it is the last thing on
        # screen -- the failure it prevents is a compile error three files
        # away, and a note scrolled off the top prevents nothing.
        if _rec_advice:
            print(_rec_advice, end="")
