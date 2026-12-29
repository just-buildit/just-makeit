"""_context/_parse.py — shared parse-block builders.

Functions that construct C parse/argument-handling fragments used by
multiple make_*_ctx() builders.
"""

from __future__ import annotations

import re

from .. import _coerce
from .. import _record
from .. import _retain
from .._keys import truthy
from .._report import Refusal
from .._types import (
    _CTYPE_META,
    _CTYPE_TO_NPY,
    _join_fmt_with_optional,
    is_array_param_type,
    array_elem_ctype,
    param_enum_spelling_error,
    param_fmt,
    param_writable,
    parse_seed,
)


def enum_symbols(Component: str, name: str) -> tuple[str, str]:
    """C symbol names for one object-scoped enum, namespaced by *Component*.

    gh-519 introduced this for properties; gh-1021 gave method parameters the
    same feature, and both index the SAME tables in the same translation unit
    — so the naming lives here, below both consumers, rather than in
    `_context._methods` where only one of them could reach it.

    A module's ``_ext.c`` ``#include``s every object's fragment into a single
    TU, and a view (gh-504) adds another type over the same ``component``. Two
    types in that TU may each reference the same ``[[enum]]``, and module-level
    ``function`` enums (gh-353) already own the module-wide pair.
    ``Component`` is the one name unique per type section, so it is what
    namespaces them (`_enumc.symbols`).

    Returns ``(index_fn, table)``.
    """
    from .. import _enumc

    return _enumc.symbols(Component, name)


def capsule_new_c(
    ptr_expr: str,
    capsule_name: str,
    owner: str,
    indent: str = "    ",
    owner_expr: str = "(PyObject *)self",
    lent_flag: str = "",
) -> str:
    """The body that lends *ptr_expr* as a named ``PyCapsule``.

    The producing half of the capsule triangle, and the peer of
    :func:`capsule_unwrap_c`. gh-788 gap 4 introduced it for an **object**
    property; gh-794 needs the identical two lines on a ``kind = "handle"``
    type, which is the shape most likely to be on the giving end of a capsule
    and was the only one that could not give one.

    Extracted for the same reason the unwrap was: this is a *contract*, not a
    call, and a second copy is a place for it to be quietly changed on one
    side only.

    Parameters
    ----------
    ptr_expr : str
        C expression for the pointer to lend (``self->handle``, ``self->h``,
        or something reached through either).
    capsule_name : str
        The name the capsule carries. Consumers name-check it, so it is
        load-bearing string data rather than a label.
    owner : str
        Display name of the owning type, for the comment only.
    indent : str
        Leading whitespace for each emitted line.
    owner_expr : str
        C expression for the Python object that owns the pointer: the one the
        capsule keeps alive.
    lent_flag : str
        C lvalue set to 1 whenever the pointer is lent (gh-2346), or ``""``
        for none. An owner whose ``close()`` would otherwise free the pointer
        reads it to defer that free to its deallocator: a consumer that keeps
        the pointer (``retain``) keeps the owner alive, not its pointer, and
        a ``close()`` that freed it anyway left the consumer reading freed
        memory. Every lend reaches this one body -- the duck-typed
        ``._capsule`` unwrap calls the same getter -- so this is the one
        place the fact is recorded.

    Notes
    -----
    **The capsule never frees the pointer.** It lends a pointer the owner
    still owns; a capsule that freed it on garbage collection would free it
    a second time in the owner's deallocator. A capsule that *owns* its
    pointer is a different feature and should look different.

    **It does keep the owner alive** (gh-2328). The helper it calls,
    ``jm_capsule_lend`` (``_coerce.CAPSULE_LEND_C``), stores a reference to the
    owner as the capsule's context, and the capsule's destructor releases
    only that reference. Before, the capsule held nothing: a consumer that
    keeps what it is passed -- a constructor capsule param (gh-790), a
    ``retain`` method param (gh-2327) -- kept the owner alive when passed the
    owner, and kept only the capsule when passed ``owner._capsule``, so the
    owner could be collected under it.

    Examples
    --------
    >>> print(capsule_new_c("self->h", "doppler.wfm.clk", "SampleClock"))
        /* Lent, not owned: the capsule never frees the pointer, and
           holds SampleClock, so the pointer lives as long as it. */
        return jm_capsule_lend((void *)(self->h),
                               "doppler.wfm.clk", (PyObject *)self);
    """
    i = indent
    mark = (
        f"{i}/* gh-2346: lent once, so close() leaves the free to dealloc. */\n"
        f"{i}{lent_flag} = 1;\n"
        if lent_flag
        else ""
    )
    return (
        f"{i}/* Lent, not owned: the capsule never frees the pointer, and\n"
        f"{i}   holds {owner}, so the pointer lives as long as it. */\n"
        f"{mark}"
        f"{i}return jm_capsule_lend((void *)({ptr_expr}),\n"
        f'{i}                       "{capsule_name}", {owner_expr});'
    )


def borrow_view_c(
    ptr_expr: str,
    count_expr: str,
    npy_enum: str = "",
    *,
    writeable: bool,
    who: str,
    descr_fn: str = "",
    arr: str = "arr",
    indent: str = "    ",
) -> str:
    """A NumPy view over memory the C state owns, pinned to ``self``.

    The one emitter for *borrow a pointer, wrap it, pin the owner* — the
    shape ``docs/memory-ownership.md`` calls "allocated by the C state struct,
    kept alive by ``self``". Two call sites had their own copy of it: the
    ``buf_field`` property (``_context/_methods.py``) and an array state's
    ``get_<name>_view()`` (``_context/_state.py``).

    **They had drifted, and one of them was wrong.** ``get_<name>_view()``
    checks ``PyArray_SetBaseObject``'s return and unwinds on failure;
    ``buf_field`` ignored it and called ``Py_INCREF(self)`` *afterwards*, so a
    failing ``SetBaseObject`` — which does not steal the reference when it
    returns ``-1`` — leaked that reference and returned an array whose base
    was never set, which is the dangling view the pin exists to prevent. That
    is the peer-implementation trap exactly: two copies of one contract, a fix
    applied to one. Emitting both from here retires it.

    ``SetBaseObject`` **steals** the reference on success, which is why the
    ``Py_INCREF`` comes first and is undone on the error path rather than
    being conditional.

    Parameters
    ----------
    ptr_expr : str
        C expression for the borrowed pointer — a struct member
        (``self->handle->buf``) or a call that returns one.
    count_expr : str
        C expression for the element count, evaluated once. It becomes the
        ``npy_intp`` dimension through ``_coerce.output_size_c``, so a
        ``size_t`` field may be passed as written: a count past
        ``NPY_MAX_INTP`` raises ``OverflowError`` instead of wrapping to a
        negative dimension (gh-1710).
    npy_enum : str
        The NumPy type enum (``NPY_CFLOAT``, ``NPY_INT16``, …).
    writeable : bool
        ``False`` clears ``NPY_ARRAY_WRITEABLE``. Deliberately explicit and
        with no default: the two existing call sites disagree — an array
        state's view is read-only, a ``buf_field`` property is not — and that
        difference is load-bearing for their consumers, so it is passed rather
        than assumed. See the asymmetry note in ``docs/memory-ownership.md``.
    who : str
        The Python-facing name the ``OverflowError`` message leads with.
    arr : str
        Name for the emitted local, for call sites that already use one.
    indent : str
        Leading whitespace for each emitted line.

    Notes
    -----
    **The pin keeps the OBJECT alive, not its state.** An explicit
    ``destroy()`` frees the state while the base still pins only the wrapper,
    so a view does not survive it. That caveat belongs in the accessor's
    docstring; it cannot be fixed here.

    Examples
    --------
    >>> print(borrow_view_c(
    ...     "self->handle->buf", "self->handle->n", "NPY_CFLOAT",
    ...     writeable=False, who="Fir.buf"))
        size_t _dim_need = (size_t)(self->handle->n);
        if (_dim_need > (size_t)NPY_MAX_INTP) {
            PyErr_Format(PyExc_OverflowError,
                "Fir.buf: output of %zu elements is too large", _dim_need);
            return NULL;
        }
        npy_intp _dim = (npy_intp)_dim_need;
        PyObject *arr = PyArray_SimpleNewFromData(
            1, &_dim, NPY_CFLOAT, (void *)(self->handle->buf));
        if (!arr) return NULL;
        PyArray_CLEARFLAGS((PyArrayObject *)arr, NPY_ARRAY_WRITEABLE);
        Py_INCREF(self);
        if (PyArray_SetBaseObject(
                (PyArrayObject *)arr, (PyObject *)self) < 0) {
            Py_DECREF(self);
            Py_DECREF(arr);
            return NULL;
        }
        return arr;
    """
    if bool(npy_enum) == bool(descr_fn):
        # Not a style preference: the element type decides which numpy
        # constructor is correct, and a call supplying both or neither has not
        # decided. Silently preferring one is how a structured borrow would
        # come back as a builtin-typed view over the same bytes.
        raise ValueError(
            "borrow_view_c: pass exactly one of npy_enum (a builtin element "
            "type) or descr_fn (a constructed record dtype); "
            f"got npy_enum={npy_enum!r}, descr_fn={descr_fn!r}"
        )
    i = indent
    ro = (
        f"{i}PyArray_CLEARFLAGS((PyArrayObject *){arr},"
        f" NPY_ARRAY_WRITEABLE);\n"
        if not writeable
        else ""
    )
    if descr_fn:
        # gh-1310: a record element type has no `NPY_*` enum -- its layout is
        # the compiler's, so it arrives as a constructed `PyArray_Descr *`
        # from `_record.dtype_c`. `PyArray_NewFromDescr` STEALS that
        # reference on the failure path as well as the success path, so the
        # new reference from `_get_dtype()` balances exactly and `_descr` is
        # never decref'd below -- the same contract the variable-output
        # record path states, and the reason both spell it out.
        make = (
            f"{i}PyArray_Descr *_descr = {descr_fn}();\n"
            f"{i}if (!_descr) return NULL;\n"
            f"{i}PyObject *{arr} = PyArray_NewFromDescr(\n"
            f"{i}    &PyArray_Type, _descr, 1, &_dim,\n"
            f"{i}    NULL, (void *)({ptr_expr}), 0, NULL);\n"
        )
    else:
        make = (
            f"{i}PyObject *{arr} = PyArray_SimpleNewFromData(\n"
            f"{i}    1, &_dim, {npy_enum}, (void *)({ptr_expr}));\n"
        )
    return (
        # gh-1710: a size_t count past NPY_MAX_INTP wrapped to a negative
        # dimension here; the shared emitter refuses it first.
        _coerce.output_size_c("_dim", count_expr, who, indent=i) + f"{make}"
        f"{i}if (!{arr}) return NULL;\n"
        f"{ro}"
        f"{i}Py_INCREF(self);\n"
        f"{i}if (PyArray_SetBaseObject(\n"
        f"{i}        (PyArrayObject *){arr}, (PyObject *)self) < 0) {{\n"
        f"{i}    Py_DECREF(self);\n"
        f"{i}    Py_DECREF({arr});\n"
        f"{i}    return NULL;\n"
        f"{i}}}\n"
        f"{i}return {arr};"
    )


#: The method-param key that makes a capsule param mandatory (gh-2360).
REQUIRED_KEY = "required"

#: The test only a MANDATORY capsule unwrap emits (`capsule_unwrap_c` with
#: ``allow_none=False``): what `_docsync` looks for in a fragment rendered
#: before its param was declared ``required = true``. Code, not the error
#: string, because the fragment reader masks string literals; whitespace-
#: tolerant, because a fragment may have been reformatted.
REQUIRED_CAPSULE_RE = re.compile(
    r"\b(\w+)_obj\s*==\s*Py_None\s*\|\|\s*\1_obj\s*==\s*NULL\b"
)


def capsule_nullable(p: dict) -> bool:
    """Whether a method's capsule param *p* accepts ``None`` (as ``NULL``).

    True unless the param declares ``required = true``: ``None`` is the
    C-side detach idiom (``set_telemetry(None)``), which is what a method
    capsule param has always meant. A kernel that refuses ``NULL`` declares
    the key, and then the binding rejects ``None`` up front with a
    ``TypeError`` and the stub types the param ``object`` -- both from this
    one answer, so the faces cannot disagree (gh-2360).

    ``required`` is the constructor's spelling of the same choice (gh-805
    §H), and it is declared ``true`` rather than ``nullable = false``
    because every manifest reader treats a bool key's ``false`` as its
    absence -- `jm script` would have replayed ``nullable = false`` away.

    Examples
    --------
    >>> capsule_nullable({"name": "t", "capsule": "x.t"})
    True
    >>> capsule_nullable({"name": "t", "capsule": "x.t", "required": True})
    False
    """
    return not truthy(p.get(REQUIRED_KEY))


def capsule_annotation(p: dict) -> str:
    """The ``.pyi`` and docstring annotation of a method's capsule param.

    Every writer of a method signature or ``Parameters`` line asks this
    rather than :func:`capsule_nullable`, so the spelling lives in one place.

    Examples
    --------
    >>> capsule_annotation({"name": "t", "capsule": "x.t"})
    'object | None'
    >>> capsule_annotation({"name": "t", "capsule": "x.t", "required": True})
    'object'
    """
    return "object | None" if capsule_nullable(p) else "object"


def required_errors(cfg: dict) -> "list[str]":
    """Every method-param ``required`` jm would not honour, by row.

    Asked at load (`_config.load`), over every object's and view's method
    params: the key must be a bool, and it means something only on a param
    that declares a ``capsule`` (gh-2360). On any other method param it
    would read as "has no default", which is a different question.

    Examples
    --------
    >>> cfg = {"o": {"methods": [{"name": "attach", "params": [
    ...     {"name": "n", "type": "int", "required": True}]}]}}
    >>> print(required_errors(cfg)[0])
    [[o.methods.params]] attach.n: required says a capsule param refuses None, and n declares no `capsule`; drop the key
    >>> cfg["o"]["methods"][0]["params"][0].update(capsule="x.t", type="t *")
    >>> required_errors(cfg)
    []
    >>> cfg["o"]["methods"][0]["params"][0]["required"] = "yes"
    >>> print(required_errors(cfg)[0])
    [[o.methods.params]] attach.n: required = 'yes' must be true or false

    Nor may it carry a ``default``: the omitted argument reaches the unwrap
    as ``None``, which ``required`` refuses, so every such call would raise
    (gh-3117).

    >>> cfg["o"]["methods"][0]["params"][0].update(
    ...     required=True, default="None")
    >>> print(required_errors(cfg)[0])
    [[o.methods.params]] attach.n: required says None is refused, and default says the argument may be left out, which passes None; drop one of the two

    A row that is not a table is the key walk's to name, not this one's:

    >>> required_errors({"o": {"methods": [{"name": "m", "params": [1]}]}})
    []
    """
    from .._config import declared_methods

    out: "list[str]" = []
    for table, m in declared_methods(cfg):
        for p in m.get("params") or []:
            if not isinstance(p, dict) or REQUIRED_KEY not in p:
                continue
            row = (
                f"[[{table}.params]] {m.get('name', '?')}.{p.get('name', '?')}"
            )
            value = p[REQUIRED_KEY]
            if not isinstance(value, bool):
                out.append(
                    f"{row}: required = {value!r} must be true or false"
                )
            elif value and not p.get("capsule"):
                out.append(
                    f"{row}: required says a capsule param refuses None, "
                    f"and {p.get('name', '?')} declares no `capsule`; "
                    "drop the key"
                )
            elif value and p.get("default"):
                out.append(
                    f"{row}: required says None is refused, and default says "
                    "the argument may be left out, which passes None; "
                    "drop one of the two"
                )
    return out


#: The init-param key that makes an ARRAY select a second constructor when
#: it is passed with elements (gh-1004, gh-2951), and means nothing on any
#: other param (gh-2697).
OPTIONAL_KEY = "optional"


def init_param_optional_errors(cfg: dict) -> "list[str]":
    """Every init-param ``optional`` jm would not honour, by row.

    Asked at load (`_config.load`), over every object's and view's
    ``init_params``. ``optional = true`` is array *dispatch*: the array's
    presence selects ``create_fn`` instead of ``<comp>_create`` (gh-1004),
    which is why ``jm object --init-param`` accepts the token only after an
    array type. On a scalar, enum, path, bytes or capsule param no binding
    reads it, yet the module ``.pyi`` read it as ``T | None = None`` and the
    docstring as ``T or None`` while the binding still parsed a plain value
    seeded with the type's zero: ``None`` raised ``TypeError`` and an
    omitted argument reached ``create()`` as ``0`` (gh-2697).

    The key is a flag, read through `_keys.truthy` -- the one reading of
    a flag, shared by every reader of it -- so a TOML bool and the strings
    ``"true"`` / ``"false"`` mean what they say: tested for truth,
    ``optional = "false"`` was a non-empty string and turned array dispatch
    ON (gh-2705). Any other value is refused at load by
    `_keys.flag_errors`, before this is asked (gh-2120).

    The refusal names what does exist: ``default`` (a literal of the type)
    or ``default_raw`` (a C expression jm passes through, gh-1099) give an
    omitted scalar its meaning, and a capsule param is nullable unless it
    declares ``required = true`` (gh-805 §H).

    Examples
    --------
    >>> cfg = {"w": {"init_params": [
    ...     {"name": "window", "type": "uint32_t", "optional": True}]}}
    >>> init_param_optional_errors(cfg)[0].split(":")[0]
    '[[w.init_params]] window'
    >>> cfg["w"]["init_params"][0].update(type="float[]", create_fn="mk")
    >>> init_param_optional_errors(cfg)
    []
    >>> cfg["w"]["init_params"][0].update(type="int", optional=False)
    >>> init_param_optional_errors(cfg)
    []
    >>> cfg["w"]["init_params"][0]["optional"] = "false"
    >>> init_param_optional_errors(cfg)
    []

    A view's ``init_params`` are asked too, and a row that is not a table
    is the key walk's to name, not this one's:

    >>> init_param_optional_errors({"w": {"views": [{"name": "v",
    ...     "init_params": [{"name": "n", "type": "int",
    ...                      "optional": True}, 1]}]}})[0].split(":")[0]
    '[[w.views.init_params]] n'
    """
    from .._config import components

    rows: "list[tuple[str, dict]]" = []
    for comp in components(cfg):
        body = cfg[comp]  # gh-2974: tables only
        rows += [
            (f"[[{comp}.init_params]]", p)
            for p in body.get("init_params") or []
        ]
        for v in body.get("views") or []:
            if isinstance(v, dict):
                rows += [
                    (f"[[{comp}.views.init_params]]", p)
                    for p in v.get("init_params") or []
                ]
    out: "list[str]" = []
    for where, p in rows:
        if not isinstance(p, dict):
            continue
        name = p.get("name", "?")
        # The value is a flag spelling: `_keys.flag_errors` refused any
        # other before this is asked (gh-2120).
        if truthy(p.get(OPTIONAL_KEY)) and not is_array_param_type(
            str(p.get("type", ""))
        ):
            out.append(
                f"{where} {name}: optional = true is array dispatch -- the"
                " array's presence selects `create_fn` -- and"
                f" {name} is {p.get('type', p.get('object', '?'))!r}, so no"
                " binding reads it. To give an omitted argument a value,"
                ' declare `default` (a literal) or `default_raw = "<C'
                ' expression>"` (a named constant, passed through); a capsule'
                " param already takes None unless it declares required ="
                " true. Drop the key"
            )
    return out


def capsule_unwrap_c(
    name: str,
    ctype: str,
    capsule_name: str,
    obj_var: str,
    fail: str,
    indent: str = "    ",
    allow_none: bool = True,
    omitted: str = "",
) -> str:
    """C that turns *obj_var* into a borrowed C pointer named *name*.

    gh-432 introduced this for a **method** parameter; gh-790 needs the
    identical unwrap in ``tp_init`` so an object can be *constructed* from
    another module's capsule. Two copies of a name-checked
    ``PyCapsule_GetPointer`` plus its duck-typed fallback is exactly the kind
    of pair that drifts — one side gains a check the other never hears about
    — so there is one emitter and two callers.

    Accepts either form, which is the whole point of the ``_capsule``
    convention: the capsule itself, or any object exposing it as a
    ``_capsule`` attribute, so a caller passes the friendly wrapper rather
    than digging the capsule out of it.

    Parameters
    ----------
    name : str
        The C local to declare and fill with the unwrapped pointer.
    ctype : str
        The pointer's C type, e.g. ``"dp_tlm_t *"``.
    capsule_name : str
        The name the capsule must carry. A mismatch is a ``ValueError`` from
        ``PyCapsule_GetPointer``, which is the check that stops a pointer
        from one module being handed to another.
    obj_var : str
        The ``PyObject *`` local holding what the caller passed.
    fail : str
        The statement to execute on failure — ``"return NULL;"`` in a method
        wrapper, ``"return -1;"`` in ``tp_init``. Passing this in is what
        lets one emitter serve both; a hard-coded ``return NULL`` inside an
        ``initproc`` compiles with a warning and returns "success".
    indent : str
        Leading whitespace for each emitted line.
    allow_none : bool
        When True (the method default), ``None`` yields a ``NULL`` pointer —
        the C-side detach idiom. When False, the pointer is mandatory and
        ``None`` is rejected up front rather than surfacing later as a failed
        ``create()`` with nothing pointing at the cause.
    omitted : str
        gh-3159: the C expression the pointer takes when the argument was
        left out, which *obj_var* says by still being ``NULL``. ``""`` when
        leaving it out is not a case of its own. Only a constructor passes
        it, and only with *allow_none*: a param that refuses ``None`` and
        yet has a default is refused before it gets here.

    A wrong object is always a ``TypeError`` naming the pointer and the capsule
    it wants (gh-2355), on a method, a constructor and a composer's owned
    pointer alike. The raw ``AttributeError`` from the ``._capsule`` lookup
    names an implementation detail instead of the requirement.

    That was once a parameter, ``explain_type_error``: gh-805 §H split it out
    of ``allow_none`` because the two had been the same question by accident,
    and a method kept the raw error "byte for byte" (gh-432). gh-2355 asked
    why a method should differ -- a wrong-type argument is a ``TypeError``
    everywhere else in the generated bindings -- and every caller then passed
    True, so the parameter had no False left to select. A flag with one value
    is a second question nobody is asking; it was removed.
    """
    disp = ctype
    if not disp.endswith("*"):
        disp += " "
    # gh-2689: a failure that releases what the wrapper holds is several
    # statements, and two of the emitted sites sit under a brace-less `if`.
    if fail.count(";") > 1:
        fail = "{ " + fail + " }"
    cap = f"{name}_cap"
    i = indent
    inner = i + "    " if allow_none else i
    # A missing `_capsule` attribute surfaces as AttributeError from
    # PyObject_GetAttrString, and "'int' object has no attribute '_capsule'"
    # names an implementation detail rather than the requirement -- so it is
    # replaced with a TypeError that says what to pass, wherever the pointer
    # is taken (gh-2355; it was constructors only, gh-790 / gh-805 §H).
    #
    # gh-794 made that replacement conditional. `_capsule` used to be a plain
    # attribute, so AttributeError was the ONLY way this lookup could fail and
    # clearing unconditionally was safe. A handle's `_capsule` is a getter that
    # raises RuntimeError("<T> is closed") over a closed handle — a real
    # diagnosis, and the one the caller most needs. Clearing it and reporting
    # "not a SampleClock" about an object that IS a SampleClock is worse than
    # unhelpful: it is false, and it sends the reader looking at the argument's
    # type instead of its lifetime. So only an AttributeError is upgraded;
    # anything else propagates untouched.
    _no_attr = (
        f"{inner}    if (!{cap}) {{\n"
        f"{inner}        if (!PyErr_ExceptionMatches(PyExc_AttributeError))\n"
        f"{inner}            {fail}\n"
        f"{inner}        PyErr_Clear();\n"
        f"{inner}        PyErr_Format(PyExc_TypeError,\n"
        f'{inner}            "{name} must be the {capsule_name} capsule"\n'
        f'{inner}            " or an object exposing it as ._capsule,"\n'
        f'{inner}            " not %s", Py_TYPE({obj_var})->tp_name);\n'
        f"{inner}        {fail}\n"
        f"{inner}    }}\n"
    )
    body = (
        f"{inner}PyObject *{cap} = {obj_var};\n"
        f"{inner}Py_INCREF({cap});\n"
        f"{inner}if (!PyCapsule_CheckExact({cap})) {{\n"
        f"{inner}    Py_DECREF({cap});\n"
        f'{inner}    {cap} = PyObject_GetAttrString({obj_var}, "_capsule");\n'
        f"{_no_attr}"
        f"{inner}}}\n"
        f"{inner}{name} = ({disp})PyCapsule_GetPointer({cap},"
        f' "{capsule_name}");\n'
        f"{inner}Py_DECREF({cap});\n"
        f"{inner}if (!{name})\n"
        f"{inner}    {fail}\n"
    )
    if allow_none:
        # gh-3159: left out (NULL) and None are two answers here.
        left_out = (
            f"if (!{obj_var}) {{\n{i}    {name} = {omitted};\n{i}}} else "
            if omitted
            else ""
        )
        return (
            f"{i}{disp}{name} = NULL;\n"
            f"{i}{left_out}if ({obj_var} != Py_None) {{\n"
            f"{body}"
            f"{i}}}"
        )
    # Mandatory: reject None up front rather than letting a NULL reach
    # create() and reporting the failure one layer away from its cause.
    return (
        f"{i}{disp}{name} = NULL;\n"
        f"{i}if ({obj_var} == Py_None || {obj_var} == NULL) {{\n"
        f"{i}    PyErr_SetString(PyExc_TypeError,\n"
        f'{i}        "{name} is required and cannot be None;"\n'
        f'{i}        " pass the {capsule_name} capsule or an object"\n'
        f'{i}        " exposing it as ._capsule");\n'
        f"{i}    {fail}\n"
        f"{i}}}\n"
        f"{body}".rstrip("\n")
    )


def _build_ml_doc(lines: list[str]) -> str:
    """Render a list of logical doc lines into adjacent C string literals.

    Each item in *lines* becomes one C string literal ending with ``\\n``.
    Continuation lines are indented with 5 spaces so the result slots
    cleanly into the 4th element of a PyMethodDef entry::

        pmd = (
            f'    {{"step", (PyCFunction)Nco_step, METH_VARARGS,\\n'
            f'     {_build_ml_doc(lines)}}},\\n'
        )

    Special characters (backslashes, double-quotes) inside *lines* are
    escaped for the C string literal automatically, and an item that is itself
    multi-line is split first (gh-633).

    That last part is not a convenience. An item carrying a raw ``\\n`` used to
    be emitted verbatim into the literal, producing an **unterminated C string**
    and a module that does not compile — quotes and backslashes were escaped on
    the very same path, so the escaping step existed and simply did not cover
    the newline. Splitting here rather than at each call site means a caller
    that hands over prose (a manifest ``doc =`` triple-quoted string, say)
    cannot reintroduce it; callers that already split see no change.

    Examples
    --------
    >>> print(_build_ml_doc(["one", "two"]))
    "one\\n"
         "two\\n"
    >>> print(_build_ml_doc(["one" + chr(10) + "two"]))
    "one\\n"
         "two\\n"
    >>> _build_ml_doc(['say "hi"'])
    '"say \\\\"hi\\\\"\\\\n"'
    """

    def _esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"')

    flat: list[str] = []
    for item in lines:
        flat.extend(item.split("\n") if "\n" in item else [item])
    return "\n     ".join(f'"{_esc(ln)}\\n"' for ln in flat)


#: The opener of jm's own range guard (gh-2144, :func:`scalar_narrow_c`), in
#: any layout a formatter gives it: an ``if`` testing a ``<name>_raw`` local
#: against a ``<stdint.h>`` ``*_MAX`` bound, cast to the parse type. It is
#: how ``_docsync`` tells a sacred fragment predating the guard.
INT_RANGE_GUARD_RE = re.compile(
    r"\bif\s*\([^;{}]*\b[A-Za-z_]\w*_raw\s*>\s*\(\s*[a-z][a-z ]*\)\s*"
    r"[A-Z][A-Z0-9]*_MAX\s*\)\s*\{"
)


def scalar_narrow_c(
    ctype: str,
    var: str,
    fail: str,
    *,
    label: str,
    meta: "dict | None" = None,
    indent: str = "    ",
) -> str:
    """Statements declaring *var* of *ctype* from its parsed ``<var>_raw``.

    The one place a scalar parsed into its row's wider ``parse_type`` local
    becomes the C type: every face that converts one -- a method or module
    function param, a constructor param, a property or ``set_<field>``
    setter, ``step()``'s input, a composer row -- ends here, and nothing
    else calls a row's ``to_c``.

    gh-2144: the cast alone wraps. ``int8_t`` given 300 parsed as an ``int``
    and arrived as 44, on every face, with no error. A row whose C type is
    narrower than its parse type carries ``bounds`` (`_types._fwint`), and
    for it this first refuses a value outside them with ``OverflowError``
    naming *label* -- as numpy 2 refuses ``np.int8(300)``. The bounds are the
    ``<stdint.h>`` macros, so the compiler states the range, not jm. Every
    other row with a parse local -- ``int64_t``, ``bool``, a complex -- is
    the bare conversion, byte for byte what it was.

    Parameters
    ----------
    ctype : str
        The C type of the local, a ``_CTYPE_META`` key with a ``parse_type``.
    var : str
        The local's name; ``<var>_raw`` holds the parsed value.
    fail : str
        The C statement(s) that leave the wrapper once the exception is set,
        e.g. ``return NULL;``, releasing whatever it already holds.
    label : str
        The Python-facing name the message leads with: the parameter, field
        or property the caller passed the value as.
    meta : dict, optional
        The ``_CTYPE_META`` row, as for :func:`scalar_parse_c`.
    indent : str, optional
        Prefixed to every line.

    Returns
    -------
    str
        The statements, each line ending in a newline.

    Examples
    --------
    >>> print(scalar_narrow_c("int64_t", "n", "return NULL;", label="n"),
    ...       end="")
        int64_t n = (int64_t)n_raw;
    >>> print(scalar_narrow_c("int8_t", "v", "return -1;", label="gain"),
    ...       end="")
        if (v_raw < (int)INT8_MIN || v_raw > (int)INT8_MAX) {
            PyErr_Format(PyExc_OverflowError,
                "gain: %lld is out of range for int8_t [%lld, %lld]",
                (long long)v_raw, (long long)INT8_MIN, (long long)INT8_MAX);
            return -1;
        }
        int8_t v = (int8_t)v_raw;
    >>> bool(INT_RANGE_GUARD_RE.search(
    ...     scalar_narrow_c("uint16_t", "v", "return -1;", label="v")))
    True
    """
    meta = _CTYPE_META[ctype] if meta is None else meta
    cast = f"{indent}{ctype} {var} = {meta['to_c'](var)};\n"
    if "bounds" not in meta:
        return cast
    lo, hi = meta["bounds"]
    # Each bound is cast to the parse type, which is signed for every narrow
    # row: a <stdint.h> may spell a bound unsigned (`UINT32_MAX` is
    # `4294967295U`), and comparing that with a signed local draws
    # -Wsign-compare. An unsigned type's floor is the literal 0.
    pt, raw, i = meta["parse_type"], f"{var}_raw", indent
    floor = f"{raw} < 0" if lo == "0" else f"{raw} < ({pt}){lo}"
    msg = f"{label}: %lld is out of range for {ctype} [%lld, %lld]"
    return (
        f"{i}if ({floor} || {raw} > ({pt}){hi}) {{\n"
        f"{i}    PyErr_Format(PyExc_OverflowError,\n"
        f'{i}        "{msg}",\n'
        f"{i}        (long long){raw}, (long long){lo}, (long long){hi});\n"
        f"{i}    {fail}\n"
        f"{i}}}\n"
        f"{cast}"
    )


def _index_c(
    src: str,
    var: str,
    fail: str,
    opener: str,
    *,
    label: str,
    ctype: str,
    meta: dict,
    indent: str = "    ",
) -> str:
    """A block converting the object *src* into ``<var>_raw``, checked.

    For a row carrying ``index`` (`_types._fwint`): a type no checked PyArg
    format char parses. ``uint64_t`` and ``size_t`` parsed through ``K``,
    which MASKS, so ``-1`` arrived as ``2**64 - 1`` and ``2**64`` as 0 before
    any check could see them (gh-2220). This takes the object instead:
    ``PyNumber_Index`` -- which is also what accepts a numpy integer, and
    refuses a ``float`` as every other integer row does -- then the row's
    checked converter, whose ``OverflowError`` is replaced by one naming
    *label*, the value and the type's range, in the words
    :func:`scalar_narrow_c` refuses a narrow row with.

    gh-2258: the converter checks the value against its own return type,
    ``unsigned long long``, not against *ctype*. Where ``size_t`` is 32 bits
    a value between ``SIZE_MAX`` and ``2**64`` passed it and wrapped on the
    cast, so the converted value is also compared with the maximum the row's
    ``limits`` names, before the cast, and refused with the same sentence.
    Where *ctype* is as wide as *parse_type* the comparison is always false
    and the compiler drops it.

    Parameters
    ----------
    src : str
        The C expression naming the ``PyObject *`` to convert.
    var : str
        The local's name; ``<var>_raw``, declared by the caller, receives
        the value.
    fail : str
        The C statement(s) that leave the wrapper once the exception is set.
    opener : str
        The line opening the block, without its indent: ``{`` for an object
        that is always there, ``if (<obj> != NULL) {`` for an optional
        argument the parse may leave ``NULL``, keeping its seeded default.
    label, ctype, meta, indent
        As for :func:`scalar_narrow_c`.

    Returns
    -------
    str
        The block, each line ending in a newline. Its one local, ``_ix``,
        is scoped to it, and a parameter cannot be spelled with a leading
        ``_`` (`_builtins.param_name_clash`).

    Examples
    --------
    >>> from just_makeit._types import _CTYPE_META
    >>> print(_index_c("o", "n", "return -1;", "{", label="n",
    ...                ctype="size_t", meta=_CTYPE_META["size_t"]), end="")
        {
            PyObject *_ix = PyNumber_Index(o);
            if (_ix == NULL) {
                return -1;
            }
            n_raw = PyLong_AsUnsignedLongLong(_ix);
            if ((n_raw == (unsigned long long)-1 && PyErr_Occurred())
                || n_raw > (unsigned long long)SIZE_MAX) {
                PyErr_Format(PyExc_OverflowError,
                    "n: %S is out of range for size_t [0, %llu]",
                    _ix, (unsigned long long)SIZE_MAX);
                Py_DECREF(_ix);
                return -1;
            }
            Py_DECREF(_ix);
        }
    """
    fn, hi = meta["index"], meta["limits"][1]
    pt, raw, i = meta["parse_type"], f"{var}_raw", indent
    # `PyErr_Format` clears the converter's exception before formatting, so
    # `%S` may run `str()` on the index. Every `index` row is unsigned: its
    # floor is 0 and its maximum prints as `%llu`.
    msg = f"{label}: %S is out of range for {ctype} [0, %llu]"
    return (
        f"{i}{opener}\n"
        f"{i}    PyObject *_ix = PyNumber_Index({src});\n"
        f"{i}    if (_ix == NULL) {{\n"
        f"{i}        {fail}\n"
        f"{i}    }}\n"
        f"{i}    {raw} = {fn}(_ix);\n"
        f"{i}    if (({raw} == ({pt})-1 && PyErr_Occurred())\n"
        f"{i}        || {raw} > ({pt}){hi}) {{\n"
        f"{i}        PyErr_Format(PyExc_OverflowError,\n"
        f'{i}            "{msg}",\n'
        f"{i}            _ix, ({pt}){hi});\n"
        f"{i}        Py_DECREF(_ix);\n"
        f"{i}        {fail}\n"
        f"{i}    }}\n"
        f"{i}    Py_DECREF(_ix);\n"
        f"{i}}}\n"
    )


def scalar_parse_c(
    ctype: str,
    src: str,
    var: str,
    fail: str,
    *,
    label: str,
    meta: "dict | None" = None,
    indent: str = "    ",
) -> str:
    """Statements declaring the C local *var* of *ctype* from one PyObject.

    The one conversion of a single Python object -- a setter's ``value``, a
    kwarg pulled out of a dict -- into a C scalar. It parses with the type's
    own ``_CTYPE_META`` format char, and where that char writes a different
    width than *ctype* (``i`` writes an ``int``, ``D`` a 16-byte
    ``Py_complex``) it parses into the row's ``parse_type`` local
    ``<var>_raw`` first and converts through :func:`scalar_narrow_c`. So a
    ``double`` keeps its fraction, a ``float _Complex`` its imaginary part, an
    ``int8_t`` local is never written four bytes wide, and a value an
    ``int8_t`` cannot hold is refused rather than wrapped (gh-2144). A row
    no checked format char parses (``uint64_t``, ``size_t``) converts
    through ``__index__`` instead, checked (:func:`_index_c`, gh-2220).

    gh-2035: written once, for an object's property setter; a composer's
    settings, segment fields and source fields each converted through
    ``PyLong_AsLong`` or a hand-kept peer table instead, so a ``double``
    setting read back truncated. Every one of those faces calls this now.

    Parameters
    ----------
    ctype : str
        The C type of the local, a ``_CTYPE_META`` key.
    src : str
        The C expression naming the ``PyObject *`` to convert.
    var : str
        The local's name. A ``parse_type`` row also declares ``<var>_raw``.
    fail : str
        The C statement run when the parse raises, e.g. ``return -1;``, and
        when the parsed value is out of range (:func:`scalar_narrow_c`).
    label : str
        The Python-facing name of the value, which a range refusal's message
        leads with.
    meta : dict, optional
        The ``_CTYPE_META`` row, when the caller already looked it up -- a
        caller that refuses an unknown type passes the row its refusal
        returned, so nothing here can raise ``KeyError``.
    indent : str, optional
        Prefixed to every line.

    Returns
    -------
    str
        The statements, each line ending in a newline.

    Examples
    --------
    >>> print(scalar_parse_c("double", "value", "v", "return -1;",
    ...                      label="gain"), end="")
        double v = 0.0;
        if (!PyArg_Parse(value, "d", &v)) return -1;
    >>> print(scalar_parse_c("int64_t", "_o", "_v", "goto fail;",
    ...                      label="n"), end="")
        long long _v_raw = 0LL;
        if (!PyArg_Parse(_o, "L", &_v_raw)) goto fail;
        int64_t _v = (int64_t)_v_raw;
    >>> got = scalar_parse_c("uint64_t", "value", "v", "return -1;",
    ...                      label="seed")
    >>> print(got.splitlines()[0]); print(got.splitlines()[-1])
        unsigned long long v_raw = 0ULL;
        uint64_t v = (uint64_t)v_raw;
    """
    meta = _CTYPE_META[ctype] if meta is None else meta
    if "index" in meta:
        # gh-2220: no format char parses it checked -- the object is
        # converted through `__index__`, then cast.
        return (
            f"{indent}{meta['parse_type']} {var}_raw = {meta['parse_zero']};\n"
            + _index_c(
                src,
                var,
                fail,
                "{",
                label=label,
                ctype=ctype,
                meta=meta,
                indent=indent,
            )
            + scalar_narrow_c(
                ctype, var, fail, label=label, meta=meta, indent=indent
            )
        )
    if "parse_type" in meta:
        return (
            f"{indent}{meta['parse_type']} {var}_raw = {meta['parse_zero']};\n"
            f'{indent}if (!PyArg_Parse({src}, "{meta["fmt"]}", &{var}_raw))'
            f" {fail}\n"
        ) + scalar_narrow_c(
            ctype, var, fail, label=label, meta=meta, indent=indent
        )
    return (
        f"{indent}{ctype} {var} = {meta['zero']};\n"
        f'{indent}if (!PyArg_Parse({src}, "{meta["fmt"]}", &{var}))'
        f" {fail}\n"
    )


def scalar_arg_c(
    pname: str,
    ptype: str,
    default: str = "",
    *,
    fail: str,
    meta: "dict | None" = None,
    default_raw: str = "",
    label: str = "",
) -> "tuple[str, str, str, str]":
    """One scalar a ``PyArg_ParseTuple*`` call fills: its four C pieces.

    The tuple-parse twin of :func:`scalar_parse_c`, and the same rule: the
    format char is the type's own (:func:`~just_makeit._types.param_fmt`), and
    a ``parse_type`` row is parsed into ``<pname>_raw``, seeded with the
    default through :func:`~just_makeit._types.parse_seed`, then converted.
    gh-2035 lifted it out of :func:`_build_params_parse` so a composer's
    serializer params and source fields stop parsing through a peer table
    that wrote an ``int`` into an ``int64_t``.

    gh-2220: a row no checked format char parses (``uint64_t``, ``size_t``:
    ``K`` masks) is parsed as an object into ``<pname>_obj``, ``NULL`` until
    the caller passes it, and converted into the seeded ``<pname>_raw``
    through ``__index__``, checked (:func:`_index_c`). Every tuple parse of a
    scalar comes here -- the constructor's, ``set_<field>()``'s, ``step()``'s
    and its overrides' too -- so that conversion is written once.

    Parameters
    ----------
    pname : str
        The parameter, which names the C local the call receives.
    ptype : str
        Its C type, a ``_CTYPE_META`` key.
    default : str, optional
        The declared default; empty for none.
    fail : str
        The C statement(s) leaving the wrapper when the parsed value is out
        of range (:func:`scalar_narrow_c`), releasing whatever the parse
        already produced: ``return NULL;`` in a method, ``return -1;`` in a
        ``tp_init``. Required, because only the caller knows which.
    meta : dict, optional
        The ``_CTYPE_META`` row, as for :func:`scalar_parse_c`.
    default_raw : str, optional
        The default as C text emitted verbatim (gh-1099): an init param's
        ``default_raw``, or the live field a ``step()`` override defaults
        to. It wins over *default* as the local's seed, as in
        :func:`~just_makeit._types.parse_seed`.
    label : str, optional
        The Python-facing name a refusal leads with, when it is not *pname*:
        ``set_<field>()`` parses its value into ``v``.

    Returns
    -------
    tuple of str
        ``(decl, fmt, addr, conv)``: the declaration(s) before the parse,
        the format char, the address the parse writes, and the conversion
        after it -- empty when the type parses into its own local. A range
        refusal's message leads with *label*, or *pname*.

    Examples
    --------
    >>> scalar_arg_c("gain", "double", "1.0", fail="return NULL;")
    ('    double gain = 1.0;', 'd', '&gain', '')
    >>> print(*scalar_arg_c("k", "int16_t", "16", fail="return NULL;")[:3],
    ...       sep="\\n")
        int k_raw = 16;
    i
    &k_raw
    >>> decl, fmt, addr, conv = scalar_arg_c("n", "size_t", "16",
    ...                                      fail="return NULL;")
    >>> print(decl, fmt, addr, sep="\\n")
        PyObject *n_obj = NULL;
        unsigned long long n_raw = 16;
    O
    &n_obj
    >>> print(conv.splitlines()[0]); print(conv.splitlines()[-1])
        if (n_obj != NULL) {
        size_t n = (size_t)n_raw;
    """
    if meta is None:
        # gh-2737: an init_param's enum spelling on a method or function
        # param reached the lookup below as a bare `KeyError`. `apply`
        # refuses it at load; this is the same sentence for a path that
        # renders without that check.
        spelled = param_enum_spelling_error(pname, ptype)
        if spelled:
            raise Refusal(spelled)
        meta = _CTYPE_META[ptype]
    fmt = param_fmt(ptype, default)
    label = label or pname
    if "parse_type" in meta:
        # gh-432 drive-by: seed the raw local with the gh-240 default (not
        # parse_zero) so an omitted defaulted arg yields the default. gh-1887:
        # through the one seed, which spells a `Py_complex` default as the
        # struct's `{re, im}`; verbatim did not compile.
        raw = f"{pname}_raw"
        decl = (
            f"    {meta['parse_type']} {raw} = "
            f"{parse_seed(ptype, default, default_raw)};"
        )
        narrow = scalar_narrow_c(ptype, pname, fail, label=label, meta=meta)
        if "index" not in meta:
            return decl, fmt, f"&{raw}", narrow.rstrip("\n")
        obj = f"{pname}_obj"
        conv = _index_c(
            obj,
            pname,
            fail,
            f"if ({obj} != NULL) {{",
            label=label,
            ctype=ptype,
            meta=meta,
        )
        return (
            f"    PyObject *{obj} = NULL;\n{decl}",
            fmt,
            f"&{obj}",
            (conv + narrow).rstrip("\n"),
        )
    # gh-240: a scalar with a `default` is optional -- seed its C local with
    # the default literal so an omitted arg yields it.
    return (
        f"    {ptype} {pname} = {default_raw or default or meta['zero']};",
        fmt,
        f"&{pname}",
        "",
    )


def scalar_raw_locals(rows) -> "frozenset[str]":
    """The locals :func:`scalar_arg_c` declares beside each of *rows*.

    *rows* are ``(name, type)`` pairs. A scalar whose format char writes
    another width -- an ``int8_t``, a ``size_t``, a ``bool``, a complex -- is
    parsed into ``<name>_raw`` and narrowed, so a sibling arg named that
    would redeclare it (gh-1525). A row no checked char parses -- a
    ``size_t``, a ``uint64_t`` -- is parsed as an object into ``<name>_obj``
    as well (gh-2220). A type jm does not know declares nothing here; the
    render refuses it. gh-2035 wrote this for the composer; the handle and
    capsule faces declare the same locals since gh-2144.

    Examples
    --------
    >>> sorted(scalar_raw_locals([("n", "size_t"), ("g", "double"),
    ...                           ("k", "int8_t")]))
    ['k_raw', 'n_obj', 'n_raw']
    """
    out = set()
    for name, ctype in rows:
        meta = _CTYPE_META.get(ctype or "", {})
        if "parse_type" in meta:
            out.add(f"{name}_raw")
        if "index" in meta:
            out.add(f"{name}_obj")
    return frozenset(out)


def _build_params_parse(
    params: list[dict],
    Component: str = "",
    enums: dict[str, list[str]] | None = None,
    records: "list[dict] | None" = None,
    sid_prefix: str = "",
    strict: bool = False,
    *,
    out_obj: str = "",
) -> tuple[str, str, str]:
    """Build parse block + C call args + cleanup for a named multi-param method.

    params: list of {"name": str, "type": str}
      Scalar types come from _CTYPE_META.
      A param carrying ``enum`` is a string-enum (gh-1021): its Python
      argument is the choice STRING, validated to the ``[[enum]]`` SSOT int
      before the C call. `Component` namespaces the tables it indexes — see
      `enum_symbols` — so it is required for those and unused otherwise.
      Array types end with '[]', e.g. "float _Complex[]"; their element type
      must be in _CTYPE_TO_NPY.  Array params expand to two C args:
      (const elem_t *name, size_t name_len).

    out_obj: the C local a variable-output binding's optional ``out=``
      buffer is parsed into, after every param (gh-2028). It is the
      trailing optional argument: it joins the optional group a defaulted
      param opened, or opens one, and is left ``NULL`` when the caller
      passes none. The binding validates and acquires the buffer itself, so
      it adds no call argument and no cleanup here. Empty (the default)
      parses no ``out=``.

    Returns (parse_block, call_args_c, cleanup):
      parse_block  — indented C code: declarations, PyArg_ParseTuple, array
                     conversion and error-exit paths with partial cleanup
      call_args_c  — comma-sep C variables/expressions for the downstream call
      cleanup      — Py_DECREF lines for all acquired numpy arrays (empty string
                     when no array params); caller must emit before every return
    """
    decl_lines: list[str] = []  # before PyArg_ParseTuple
    addr_exprs: list[str] = []  # &name args for PyArg_ParseTuple
    fmt_chars: list[str] = []  # format characters
    conv_lines: list[str] = []  # after PyArg_ParseTuple (scalars needing to_c)
    arr_acq: list[str] = []  # array acquisition lines (after ParseTuple)
    call_args: list[str] = []  # final C args to pass
    arr_names: list[str] = []  # arr variable names for Py_DECREF cleanup
    # gh-2657: the defaulted arrays among them, which may still be NULL.
    nullable_arrs: set[str] = set()
    # gh-1272: borrowed `PyBytes` from `PyUnicode_FSConverter`, released AFTER
    # the C call has copied the string. A method's borrow outlives the parse
    # block -- unlike an array's, which `arr_acq` owns -- so it goes in the
    # `cleanup` the caller emits before every return, next to the DECREFs.
    #
    # gh-2689: EVERY path, not those declared so far -- the parse converted
    # them all before any conv or acquisition runs, so each refusal after it
    # owes every one, and `_coerce.held_release` is the one emitter of that
    # debt (the module-function peer, `_render._build_params_parse`, calls it
    # too).
    path_names: list[str] = [p["name"] for p in params if p["type"] == "path"]
    # gh-2144: a scalar's, an enum's and a capsule's refusal run after the
    # parse, before `arr_acq`, so no array is held yet -- only the paths.
    conv_release = _coerce.held_release(paths=path_names)
    range_fail = (conv_release + " return NULL;").lstrip()

    for p in params:
        pname = p["name"]
        ptype = p["type"]

        # gh-1272: the pseudo-types. `_types.PSEUDO_TYPES` is the SSOT and its
        # own comment already scoped it to "component `init_params` and the
        # `params` / `arg_type` of methods and module functions" -- so
        # `_config._usable_ctype` has been answering "yes, a binding exists"
        # for these on this face all along, while the renderer four lines
        # down raised a bare `KeyError: 'path'` from inside `_CTYPE_META`.
        # Validation said yes and rendering crashed.
        #
        # The handlers are `_coerce`'s, not a second copy: the same five
        # primitives the init-param face (gh-515) and the module-function
        # face (gh-353) already call. What differs per face is only WHERE the
        # release goes, which is the one thing spelled out here.
        if ptype == "path":
            decl_lines.append("    " + _coerce.path_decl(pname))
            fmt_chars.append(_coerce.path_fmt())
            addr_exprs.append(_coerce.path_addr(pname))
            call_args.append(_coerce.path_call_expr(pname))
        elif ptype == "bytes":
            # No release step, deliberately: `y#` borrows the object's own
            # buffer rather than creating a reference, and the args tuple
            # keeps it alive for the call. The callee must copy, exactly as
            # it must for a path.
            decl_lines.extend("    " + ln for ln in _coerce.bytes_decl(pname))
            fmt_chars.append(_coerce.bytes_fmt())
            addr_exprs.append(_coerce.bytes_addr(pname))
            call_args.append(_coerce.bytes_call_exprs(pname))
        elif p.get("enum"):
            # gh-1021: parse the choice string with `s` and validate it to its
            # SSOT int, mirroring the module-function emitter in
            # `_render._build_params_parse` — the difference is only the
            # symbol namespace (`enum_symbols`), because an object's tables
            # live in a TU that a module's bare `_enum_index` also occupies.
            #
            # No cleanup on the failure path: `conv_lines` are emitted BEFORE
            # `arr_acq`, so no array has been acquired yet when this runs. The
            # capsule branch below relies on the same ordering.
            # gh-1021 follow-up: `enum` is checked FIRST, so it silently won
            # over both of these — an array param generated a scalar string
            # parse against a kernel expecting `(const T *, size_t)`, and a
            # capsule param dropped its unwrap entirely. The property path
            # already refuses the same pair (`enum` + `buf_field`) with the
            # same reasoning: a sequence of enum strings has no decoded form.
            if is_array_param_type(ptype):
                raise ValueError(
                    f"param '{pname}': `enum` is not supported on an array "
                    f"parameter ({ptype}) — a sequence of enum strings has "
                    f"no decoded form. Drop `enum`, or make the parameter a "
                    f"scalar `int`."
                )
            if p.get("capsule"):
                raise ValueError(
                    f"param '{pname}': `enum` and `capsule` are two different "
                    f"parameters. One takes a choice string, the other a "
                    f"foreign pointer. Declare two, or drop one."
                )
            ename = p["enum"]
            index_fn, table = enum_symbols(Component, ename)
            # Name the choices, exactly as the PROPERTY setter does for the
            # same enum on the same object — a caller who hits both should not
            # meet two styles of the same refusal. Absent registry (the `bind`
            # path) simply drops the suffix.
            _choices = ", ".join((enums or {}).get(ename, []))
            _suffix = f" (choices: {_choices})" if _choices else ""
            fmt_chars.append("s")
            # gh-240: a defaulted enum is optional, and its C local seeds to
            # the default CHOICE STRING so an omitted argument validates to
            # that choice. A required one seeds to "" — an invalid choice, but
            # PyArg fills it before the lookup runs.
            decl_lines.append(
                f'    const char *{pname} = "{p.get("default") or ""}";'
            )
            addr_exprs.append(f"&{pname}")
            # gh-1026: through the shared emitter, like every other face.
            from .. import _enumc

            conv_lines.append(
                _enumc.validate_c(
                    pname,
                    ename,
                    enums,
                    prefix=Component,
                    cleanup=conv_release,
                )
            )
            call_args.append(f"_arg_{pname}")
        elif is_array_param_type(ptype):
            elem_ct = array_elem_ctype(ptype)
            # gh-1405: rows of the author's struct. The struct name IS the C
            # element type, and there is no typenum -- the acquisition takes
            # the record's cached descr, built from the compiler's own
            # layout, so the bytes this reads are the bytes C wrote.
            _rec = _record.declared(records, elem_ct)
            npy_enum = "" if _rec else _CTYPE_TO_NPY[elem_ct]
            elem_disp = elem_ct
            obj_var = f"{pname}_obj"
            arr_var = f"{pname}_arr"

            decl_lines.append(f"    PyObject *{obj_var} = NULL;")
            fmt_chars.append("O")
            addr_exprs.append(f"&{obj_var}")

            # Build error path: decref all arrays acquired so far.
            prior_decrefs = _coerce.held_release(
                arr_names, path_names, nullable_arrs
            )
            # gh-2657: a defaulted array is acquired inside a branch, into
            # `got`, and published to `arr_var` only when the caller passed
            # one; every line below names `acq_var`.
            defaulted = _coerce.defaulted_array(p)
            acq_var = f"{pname}_got" if defaulted else arr_var
            acq_start = len(arr_acq)
            is_out = param_writable(p)
            npy_flags = (
                "NPY_ARRAY_C_CONTIGUOUS | NPY_ARRAY_WRITEABLE"
                if is_out
                else "NPY_ARRAY_C_CONTIGUOUS"
            )
            const_qual = "" if is_out else "const "
            # gh-581: an `out` param names the caller's own buffer, so require
            # the exact dtype before FROM_OTF gets a chance to cast it into a
            # temp the callee fills and we then discard.
            if is_out:
                arr_acq.append(
                    _coerce.out_buffer_guard(
                        obj_var,
                        npy_enum,
                        label=pname,
                        decrefs=prior_decrefs.strip(),
                    ).rstrip("\n")
                )
            arr_acq.append(
                _coerce.input_array_acq(
                    npy_enum=npy_enum,
                    dtype_fn=f"{sid_prefix}_{pname}" if _rec else "",
                    obj_var=obj_var,
                    arr_var=acq_var,
                    label=pname,
                    flags=npy_flags,
                    fail=f"{prior_decrefs} return NULL;".strip(),
                    # gh-1426 B: an `out` param already has its own exact
                    # guard above (gh-581), so `strict` speaks only for
                    # the INPUT side and does not double it.
                    strict=strict and not is_out,
                    expect=_CTYPE_META.get(elem_ct, {}).get("py_type", ""),
                    hint=_coerce.str_hint(p),
                ).rstrip("\n")
            )
            # gh-805 §C: an opt-in rank guard, before the length is taken —
            # `PyArray_SIZE` on a 2-D array silently yields its total element
            # count, which is a valid-looking length for a 1-D contract.
            # gh-1999: and the elements_per_sample guard beside it, both
            # through the one emitter every acquisition site calls.
            _shape = _coerce.array_shape_guard(
                p, acq_var, prior_decrefs.strip()
            )
            # gh-2945: an omittable array's guards run only once it is
            # known to have elements, inside its own branch.
            if _shape and not defaulted:
                arr_acq.append(_shape.rstrip("\n"))
            if defaulted:
                arr_acq[acq_start:] = [
                    _coerce.defaulted_array_acq(
                        pname,
                        obj_var,
                        arr_var,
                        f"{const_qual}{elem_disp}",
                        "\n".join(arr_acq[acq_start:]),
                        acq_var,
                        _coerce.elements_per_sample(p),
                        _shape,
                    )
                ]
                nullable_arrs.add(arr_var)
            else:
                arr_acq.append(
                    f"    {const_qual}{elem_disp} *{pname} = "
                    f"({const_qual}{elem_disp} *)PyArray_DATA({arr_var});\n"
                    + _coerce.array_len_c(
                        pname, arr_var, _coerce.elements_per_sample(p)
                    )
                )
            arr_names.append(arr_var)
            call_args.extend([pname, f"{pname}_len"])
        elif p.get("capsule"):
            # gh-432: a foreign C pointer crossing as a named PyCapsule.
            # Parsed as a raw object; unwrapped after ParseTuple (before any
            # array acquisition, so an unwrap error needs no cleanup):
            #   None                        -> NULL (the C-side detach idiom)
            #   PyCapsule("<name>")         -> its pointer (name-checked)
            #   anything with a `_capsule`  -> that attribute, then as above
            # The `_capsule` duck-typing lets callers pass the friendly
            # wrapper object rather than digging the capsule out themselves.
            # gh-2327: named by `_retain.obj_var`, which the swap that keeps
            # a retained param's owner reads too.
            obj_var = _retain.obj_var(pname)
            decl_lines.append(f"    PyObject *{obj_var} = Py_None;")
            fmt_chars.append("O")
            addr_exprs.append(f"&{obj_var}")
            # gh-790: the unwrap moved to `capsule_unwrap_c` so tp_init can
            # reuse it verbatim. A method param takes None as NULL (the
            # detach idiom) unless it declares `required = true` (gh-2360),
            # and returns NULL on failure.
            conv_lines.append(
                capsule_unwrap_c(
                    pname,
                    ptype,
                    p["capsule"],
                    obj_var,
                    range_fail,
                    allow_none=capsule_nullable(p),
                )
            )
            call_args.append(pname)
        else:
            # gh-1021 / gh-2737: an init_param's enum spelling (`enum:<name>`,
            # `string_enum:a,b`) is refused inside `scalar_arg_c`, naming the
            # `enum` key a method parameter spells it with.
            # gh-1271: `z` where the parameter declared NULL as a value, `s`
            # otherwise -- `scalar_arg_c` asks the shared predicate, so the
            # stub's `str | None` and this char cannot disagree. gh-2035: the
            # one tuple-parse slot, which a composer's rows call too.
            decl, fmt, addr, conv = scalar_arg_c(
                pname, ptype, p.get("default") or "", fail=range_fail
            )
            decl_lines.append(decl)
            fmt_chars.append(fmt)
            addr_exprs.append(addr)
            if conv:
                conv_lines.append(conv)
            call_args.append(pname)

    # gh-238/gh-240: named methods are positional-OR-keyword (matching functions
    # and constructors). Each param name is a kwarg; a param with a `default`
    # goes after the `|` (optional). The wrapper must take a `PyObject *kwds`.
    kwnames = "".join(f'"{p["name"]}", ' for p in params)
    joined, joined_fmt = params, fmt_chars
    if out_obj:
        # gh-2028: an optional argument after every param, which is the rule
        # a defaulted param follows -- so it is asked of the same join rather
        # than spelled again: `|O` when nothing was optional yet, `O` inside
        # the group a `default` opened (gh-802).
        decl_lines.append(f"    PyObject *{out_obj} = NULL;")
        addr_exprs.append(f"&{out_obj}")
        kwnames += '"out", '
        joined = [*params, {"name": "out", "default": "NULL"}]
        joined_fmt = [*fmt_chars, "O"]
    fmt_str = _join_fmt_with_optional(joined_fmt, joined)
    addr_str = ", ".join(addr_exprs)
    lines = (
        [f"    static char *_kwlist[] = {{{kwnames}NULL}};"]
        + decl_lines
        + [
            f'    if (!PyArg_ParseTupleAndKeywords(args, kwds, "{fmt_str}",',
            f"            _kwlist, {addr_str}))",
            "        return NULL;",
        ]
        + conv_lines
        + arr_acq
    )
    # gh-1272: the path borrow is released with the array DECREFs, which the
    # caller emits after the C call has copied the string (gh-219's rule) and
    # on every error path after the parse. `Py_XDECREF` is NULL-safe, so it is
    # correct even where `PyUnicode_FSConverter` never ran.
    cleanup = "".join(
        f"    {_coerce.array_release(a, a in nullable_arrs)}\n"
        for a in arr_names
    ) + "".join(f"    {_coerce.path_release(n)}\n" for n in path_names)
    return "\n".join(lines) + "\n", ", ".join(call_args), cleanup


def _step_parse_block(
    sample_type: str,
    samp: dict,
    ctrl: "list[tuple[str, str, str]]" = (),
) -> str:
    """4-space-indented parse block for step(); ends without trailing newline.

    Uses 'x_raw' as the intermediate parse variable so to_c("x") works
    (the to_c lambdas append '_raw' to the base name they receive).

    ``ctrl`` is the controllable per-call override list (gh-240): each entry
    ``(name, c_display_type, pyarg_fmt)`` becomes a **positional-optional**
    argument after ``x`` — ``step(x[, gain])``. step() stays positional-only
    (never METH_KEYWORDS) because a keyword call costs ~3.4x the call on this
    per-sample hot path. Each override defaults to the live ``self->handle->``
    field, so omitting it is free and the override is non-persistent. Empty
    ``ctrl`` reproduces the original byte-for-byte (the ``|`` is absent).
    Each parses at its row's width (:func:`ctrl_parse_c`).

    ``x`` is parsed through the one tuple-parse slot, :func:`scalar_arg_c`
    (gh-2220): it parsed with its row's format char into a local it declared
    itself, so a ``size_t`` input took the masking ``K`` after the slot
    stopped using it, and ``-1`` arrived as ``2**64 - 1``.
    """
    decl, fmt, addr, conv = scalar_arg_c(
        "x", sample_type, fail="return NULL;", meta=samp
    )
    if "parse_type" not in samp:
        # `x` is required, so PyArg always writes it and the slot's seed is
        # never read. Left unseeded, as every module object's sacred `step()`
        # fragment spells it, so routing it here moves no fragment's unit.
        decl = f"    {sample_type} x;"
    ctrl_locals, ctrl_fmt, ctrl_refs, ctrl_narrow = ctrl_parse_c(ctrl)
    ctrl_fmt = "|" + ctrl_fmt if ctrl else ""
    return (
        f"{decl}\n"
        f"{ctrl_locals}"
        f'    if (!PyArg_ParseTuple(args, "{fmt}{ctrl_fmt}",'
        f" {addr}{ctrl_refs}))\n"
        f"        return NULL;\n" + (f"{conv}\n" if conv else "") + ctrl_narrow
    ).rstrip("\n")


def ctrl_parse_c(
    ctrl: "list[tuple[str, str, str]]", fail: str = "return NULL;"
) -> "tuple[str, str, str, str]":
    """The four pieces of parsing ``step()`` / ``steps()``'s controllable
    overrides, one per ``(name, ctype, fmt)`` entry of *ctrl* (gh-240).

    Each override defaults to the live ``self->handle-><name>`` field. It is
    parsed through the one tuple-parse slot, :func:`scalar_arg_c`: a row
    with a ``parse_type`` parses into ``<name>_raw`` at that width and is
    narrowed after the parse, as every other face is. gh-1952 / gh-2144:
    these parsed straight into the field's own type, so ``int8_t k`` took
    the four bytes ``i`` writes -- a write past the local -- and a value it
    cannot hold wrapped. gh-2220: then into a local of their own beside the
    slot, so a ``size_t`` kept the masking ``K`` the slot had dropped.

    Parameters
    ----------
    ctrl : list of tuple of str
        ``(name, ctype, pyarg_fmt)`` per controllable field. The format char
        is the slot's, :func:`scalar_arg_c`, whatever the tuple says, so it
        always matches the address beside it.
    fail : str, optional
        The statement(s) leaving the wrapper on a range refusal.

    Returns
    -------
    tuple of str
        ``(locals, fmt, refs, narrow)``: the declarations before the parse,
        the format chars, the ``, &<local>`` addresses, and the statements
        after it. All empty for an empty *ctrl*.

    Examples
    --------
    >>> loc, fmt, refs, narrow = ctrl_parse_c([("g", "float", "f")])
    >>> print(loc, fmt, refs, repr(narrow), sep="|")
        float g = self->handle->g;
    |f|, &g|''
    >>> loc, fmt, refs, narrow = ctrl_parse_c([("k", "int8_t", "i")])
    >>> print(loc, refs, sep="|")
        int k_raw = self->handle->k;
    |, &k_raw
    >>> "int8_t k = (int8_t)k_raw;" in narrow
    True
    >>> ctrl_parse_c([("n", "size_t", "O")])[1:3]
    ('O', ', &n_obj')
    """
    locals_, fmt, refs, narrow = "", "", "", ""
    for name, ctype, _f in ctrl:
        decl, f, addr, conv = scalar_arg_c(
            name, ctype, fail=fail, default_raw=f"self->handle->{name}"
        )
        locals_ += f"{decl}\n"
        fmt += f
        refs += f", {addr}"
        narrow += f"{conv}\n" if conv else ""
    return locals_, fmt, refs, narrow
