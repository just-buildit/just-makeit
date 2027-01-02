"""
_capsule.py — code generator for ``kind = "capsule"`` modules (gh-286).

A capsule module exposes its C state as free functions over an opaque
``PyCapsule`` instead of a ``PyTypeObject``:

    state = <backing>_create(<init params>)      # -> capsule
    y     = <backing>_execute(state, x, out)     # numpy in -> numpy view
            <backing>_reset(state)
            <backing>_destroy(state)
    v     = <backing>_get_<prop>(state)
            <backing>_set_<prop>(state, v)        # writable props only

The generated binding is pure glue — capsule lifetime, the use-after-destroy
guard, numpy marshaling, and the optional GIL release. The kernel bodies stay
hand-written in ``<backing>_core.c``. This mirrors doppler's hand-written
``ddc_fn`` extension exactly, so that module can drop ``no_generate`` and adopt
``kind = "capsule"``.
"""

from __future__ import annotations

from pathlib import Path

from . import _coerce
from . import _inflight
from . import _config as C
from ._keys import KIND_PROPERTY_DEAD_KEYS, truthy
from . import _csym as CSYM
from ._builtins import require_scope_names
from . import _modplatforms
from ._context._diagnostics import pending_error_c
from . import _render as R
from . import _procglobal
from . import _types as T
from . import _incpath as INC
from ._context._diagnostics import (
    property_declared_raise,
    property_raises_doc,
    setter_call_c,
)
from ._context._methods import validate_setter_error
from ._context._modpath import module_docstring_lines, module_m_doc
from ._context._parse import (
    _build_ml_doc,
    scalar_arg_c,
    scalar_parse_c,
    scalar_raw_locals,
)
from ._report import Refusal

# ── small type helpers ───────────────────────────────────────────────────────


#: gh-2009: what a constructor row that parses scalars only says after it
#: refuses an array -- where a constructor array IS supported.
CTOR_ARRAY_HOME = (
    "a constructor array is supported on an object's `[[<obj>.init_params]]`"
)


def scalar_meta(ptype: str, where: str, home: str = "") -> dict:
    """The ``_CTYPE_META`` row of one scalar a kind module converts.

    The one lookup behind a scalar's parse (gh-2144: through
    ``_context/_parse.scalar_arg_c``) and :func:`_to_py`, which every
    capsule and handle row that crosses as a single C scalar reaches: a
    capsule's ``init_params`` and ``properties``; a handle's ``create_args``,
    factory ``init_params``, method scalar ``args`` and ``returns``, and
    getter ``fields``.

    gh-2009: it indexed ``_CTYPE_META`` directly, so a type outside it -- an
    array such as ``"float[]"``, or a spelling jm does not know -- left
    ``jm apply`` as a bare ``KeyError: 'float[]'`` from inside the renderer,
    naming neither the module nor the row. It is refused here instead, as
    one ``error:`` line naming both. ``apply`` renders into a throwaway tree
    first, so the refusal leaves the project byte-identical.

    Refused at the lookup, not by a check in front of the emitters: each row
    reaches this only after its own other shapes (``path``, ``string``,
    ``bytes``, ``enum``, a method's array argument) have branched away, so a
    check beside it would have to restate every one of those branches, and
    would refuse a row that works the day it fell behind one.

    Parameters
    ----------
    ptype : str
        The row's declared ``type``.
    where : str
        The row, as the refusal names it, e.g.
        ``capsule module 'cap' init_params row 'h'``.
    home : str, optional
        Said after an array is refused: where one is supported instead.
        :data:`CTOR_ARRAY_HOME` on a constructor row.

    Returns
    -------
    dict
        ``_CTYPE_META[ptype]``.

    Raises
    ------
    Refusal
        When *ptype* is not a scalar jm converts.

    Examples
    --------
    >>> scalar_meta("double", "x")["fmt"]
    'd'
    >>> try:
    ...     scalar_meta("float[]", "capsule module 'cap' init_params row 'h'",
    ...                 CTOR_ARRAY_HOME)
    ... except Refusal as e:
    ...     print(e)
    capsule module 'cap' init_params row 'h': `type = "float[]"` is an array, and this row crosses as one C scalar; a constructor array is supported on an object's `[[<obj>.init_params]]`.
    """
    meta = T._CTYPE_META.get(ptype)
    if meta is not None:
        return meta
    if str(ptype).rstrip().endswith("]"):
        why = (
            f'`type = "{ptype}"` is an array, and this row crosses as one C '
            f"scalar"
        )
        if home:
            why += f"; {home}"
    else:
        why = (
            f"unknown type '{ptype}'; jm converts this value as one C "
            f"scalar, one of {', '.join(sorted(T._CTYPE_META))}"
        )
    raise Refusal(f"{where}: {why}.")


def _to_py(ptype: str, expr: str, where: str) -> str:
    """C expression converting a scalar C value to a new PyObject.

    Refuses a type that is not a scalar jm converts, naming *where*; see
    :func:`scalar_meta`.
    """
    return scalar_meta(ptype, where)["to_py"](expr)


def _array_elem_npy(array_type: str) -> tuple[str, str]:
    """Return (C element type, NPY enum) for an ``T[]`` array type."""
    parsed = T.parse_array_type(array_type) or None
    elem = array_type[:-2].strip() if array_type.endswith("[]") else array_type
    if parsed:
        elem = parsed[0]
    npy = T._CTYPE_TO_NPY.get(elem)
    if npy is None:
        # gh-2132: the one predicate every array reader asks, so this
        # face names the spelling that works, as `jm method` does.
        why = T.array_type_error(array_type) or (
            f"unsupported array element type '{elem}'"
        )
        raise ValueError(f"capsule: {why}")
    return elem, npy


# ── per-function emitters ────────────────────────────────────────────────────

#: gh-1525: what :func:`_emit_create` declares beside the init params, which
#: become its C locals verbatim. Its signature is ``(mod, args)``, not a
#: method's ``(self, args, kwds)``, and it holds the wrapper in ``w`` and the
#: capsule in ``cap`` -- an init param named any of those redeclared it.
CREATE_LOCALS = frozenset({"mod", "w", "cap"})


def arg_scopes(
    cfg: dict, module: str
) -> "list[tuple[str, str, list, frozenset[str]]]":
    """Every generated wrapper whose C locals a manifest name becomes.

    ``(owner, C function, params, declares)`` -- the arguments
    :func:`~just_makeit._builtins.require_param_names` takes, plus the
    wrapper they describe, which is how
    ``tests/test_gh1525_kind_arg_local_names.py`` holds *declares* to the
    rendered C. The execute / reset / property wrappers name nothing after
    the manifest, so only ``create`` is here.
    """
    backing = C.capsule_backing(cfg, module)
    ips = C.module_init_params(cfg, module)
    return [
        (
            f"capsule module '{module}' init_params",
            f"_fn_{backing}_create",
            ips,
            # gh-2144: a narrow param parses into `<name>_raw`.
            CREATE_LOCALS | scalar_raw_locals((p[0], p[1]) for p in ips),
        )
    ]


def _emit_create(
    backing: str, sym: str, init_params: list[tuple], module: str
) -> str:
    names = [p[0] for p in init_params]
    # gh-1952 / gh-2144: each param through the method face's one
    # tuple-parse slot -- at its row's width, then narrowed with a range
    # check. It parsed straight into the declared type, so an `int8_t` took
    # the four bytes `i` writes.
    decls, fmt, addrs, convs = "", "", [], ""
    for p in init_params:
        meta = scalar_meta(
            p[1],
            f"capsule module '{module}' init_params row '{p[0]}'",
            CTOR_ARRAY_HOME,
        )
        decl, f, addr, conv = scalar_arg_c(
            p[0], p[1], fail="return NULL;", meta=meta
        )
        decls += f"{decl}\n"
        fmt += f
        addrs.append(addr)
        convs += f"{conv}\n" if conv else ""
    call_args = ", ".join(names)
    parse = (
        f'    if (!PyArg_ParseTuple(args, "{fmt}", {", ".join(addrs)}))\n'
        f"        return NULL;\n{convs}"
        if init_params
        else "    (void)args;\n"
    )
    return f"""static PyObject *
_fn_{backing}_create(PyObject *mod, PyObject *args)
{{
    (void)mod;
{decls}{parse}
    /* calloc: the in-flight count (gh-2272) starts at zero. */
    _wrap_t *w = (_wrap_t *)calloc(1, sizeof(_wrap_t));
    if (!w) return PyErr_NoMemory();

    w->state = {sym}_create({call_args});
    if (!w->state) {{
        free(w);
{pending_error_c("return NULL;")}        return PyErr_NoMemory();
    }}
    w->destroyed = 0;

    PyObject *cap = PyCapsule_New(w, _CAPS, _wrap_destructor);
    if (!cap) {{ {sym}_destroy(w->state); free(w); return NULL; }}
    return cap;
}}
"""


def _emit_execute(backing: str, sym: str, method: dict) -> str:
    """Emit a ``variable_output`` execute: numpy-in -> caller-owned numpy view.

    Signature mirrors jm's variable-output-with-capacity form::

        size_t <backing>_<name>(state, const IN *in, size_t n_in,
                                OUT *out, size_t max_out);
    """
    name = method["name"]
    in_elem, in_npy = _array_elem_npy(method["arg_type"])
    out_elem, out_npy = _array_elem_npy(method["return_type"])
    # gh-2272 (gh-2267): through the one emitter, so the released call is
    # counted on the wrapper and `destroy` waits for it.
    from ._context._methods import _nogil_call

    call = _nogil_call(
        "size_t",
        "n_out",
        f"{sym}_{name}(w->state, in_data, n_in, out_data, max_out)",
        truthy(method.get("nogil")),
        owner="w",
        # gh-2273: both arrays are converted after `_get_wrap` ran.
        release="Py_DECREF(x_arr); Py_DECREF(out_arr);",
        # A capsule method declares no refusal to name (gh-2574).
        why="",
        status="",
        # gh-3073's `exclusive` is an object's key; a capsule's wrapper
        # has none, so its calls may overlap as before.
        exclusive="",
        gone=f"{backing}_state has already been destroyed",
    )
    _out_guard = _coerce.out_buffer_guard(
        "out_obj", out_npy, decrefs="Py_DECREF(x_arr);"
    )
    # gh-1716: the slice below clamps, so nothing is READ past `out` -- but
    # a count past `max_out` means the kernel wrote past it, and a quietly
    # trimmed view would hand back data from a call that overran.
    _n_out_guard = _coerce.returned_count_c(
        "n_out", "max_out", f"{backing}_{name}", "Py_DECREF(out_arr);"
    )
    return f"""static PyObject *
_fn_{backing}_{name}(PyObject *mod, PyObject *args)
{{
    (void)mod;
    PyObject *cap, *x_obj, *out_obj;
    if (!PyArg_ParseTuple(args, "OOO", &cap, &x_obj, &out_obj))
        return NULL;

    _wrap_t *w = _get_wrap(cap);
    if (!w) return NULL;

    PyArrayObject *x_arr =
        {_coerce.array_arg("x_obj", in_npy, "NPY_ARRAY_C_CONTIGUOUS", "x")};
    if (!x_arr) return NULL;

{_out_guard}    PyArrayObject *out_arr =
        {_coerce.array_arg("out_obj", out_npy, "NPY_ARRAY_C_CONTIGUOUS | NPY_ARRAY_WRITEABLE", "out")};
    if (!out_arr) {{ Py_DECREF(x_arr); return NULL; }}

    size_t n_in    = (size_t)PyArray_SIZE(x_arr);
    size_t max_out = (size_t)PyArray_SIZE(out_arr);

    const {in_elem} *in_data  = (const {in_elem} *)PyArray_DATA(x_arr);
    {out_elem} *out_data = ({out_elem} *)PyArray_DATA(out_arr);
{call}    Py_DECREF(x_arr);
{_n_out_guard}
    /* Return out_arr[:n_out] — zero-copy view into the caller's buffer. */
    PyObject *stop  = PyLong_FromSsize_t((Py_ssize_t)n_out);
    PyObject *slice = stop ? PySlice_New(NULL, stop, NULL) : NULL;
    Py_XDECREF(stop);
    PyObject *view  = slice ? PyObject_GetItem((PyObject *)out_arr, slice)
                            : NULL;
    Py_XDECREF(slice);
    Py_DECREF(out_arr);
    return view;
}}
"""


def _emit_void_method(backing: str, sym: str, method: dict) -> str:
    """A bare ``(state) -> None`` method (e.g. reset).

    gh-2259: ``nogil`` releases the GIL around the call, as it does for
    :func:`_emit_execute`; it was accepted here and ignored. Through the
    emitter an object method's kernel call uses.
    """
    from ._context._methods import _nogil_call

    name = method["name"]
    call = _nogil_call(
        "",
        "",
        f"{sym}_{name}(w->state)",
        truthy(method.get("nogil")),
        owner="w",
        release="",
        why="",
        status="",
        # gh-3073's `exclusive` is an object's key; a capsule's wrapper
        # has none, so its calls may overlap as before.
        exclusive="",
        gone=f"{backing}_state has already been destroyed",
    )
    return f"""static PyObject *
_fn_{backing}_{name}(PyObject *mod, PyObject *args)
{{
    (void)mod;
    PyObject *cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return NULL;
    _wrap_t *w = _get_wrap(cap);
    if (!w) return NULL;
{call}    Py_RETURN_NONE;
}}
"""


def _emit_destroy(backing: str, sym: str) -> str:
    return f"""static PyObject *
_fn_{backing}_destroy(PyObject *mod, PyObject *args)
{{
    (void)mod;
    PyObject *cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return NULL;
    _wrap_t *w = _get_wrap(cap);
    if (!w) return NULL;
    /* gh-2272: refuse new calls first, then wait for a running one. */
    w->destroyed = 1;
{_inflight.wait("w", "w->destroyed = 0; return NULL;", "    ")}    {sym}_destroy(w->state);
    w->state     = NULL;
    Py_RETURN_NONE;
}}
"""


def _emit_getset(backing: str, sym: str, prop: dict, module: str) -> str:
    name, ptype = prop["name"], prop["type"]
    where = f"capsule module '{module}' properties row '{name}'"
    # gh-2813: a row naming its own function was accepted and ignored.
    _dead = [k for k in KIND_PROPERTY_DEAD_KEYS if k in prop]
    if _dead:
        raise Refusal(
            f"{where}: `{'`, `'.join(_dead)}` is not read -- the binding "
            f"always calls {CSYM.property_getter(sym, name)}()"
            + (
                f" and {CSYM.property_setter(sym, name)}()"
                if truthy(prop.get("writable"))
                else ""
            )
            + ". Name the C functions that way, or drop the key."
        )
    # gh-2214: `error` needs the setter call it tests.
    validate_setter_error(
        where,
        prop,
        no_setter=""
        if truthy(prop.get("writable"))
        else "a read-only property has no setter. Add writable = true, or"
        " drop error.",
    )
    value = _to_py(
        ptype, f"{CSYM.property_getter(sym, name)}(w->state)", where
    )
    out = f"""static PyObject *
_fn_{backing}_get_{name}(PyObject *mod, PyObject *args)
{{
    (void)mod;
    PyObject *cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return NULL;
    _wrap_t *w = _get_wrap(cap);
    if (!w) return NULL;
    return {value};
}}
"""
    if truthy(prop.get("writable")):
        # gh-1952 / gh-2144: the value parses as one object and converts
        # through the setter faces' one conversion, at its row's width and
        # range-checked. It parsed straight into the declared type.
        # The setter's own locals carry a leading underscore: the converted
        # local is named for the property (`double value`), so a source
        # object, handle or wrapper called `value`, `cap` or `w` would be
        # declared twice and the module would not compile.
        parse = scalar_parse_c(
            ptype,
            "_value_obj",
            name,
            "return NULL;",
            label=name,
            meta=scalar_meta(ptype, where),
        )
        # gh-2214: with `error` the setter's int is tested, and a refusal
        # raises from this free function, which returns a PyObject *.
        setter = CSYM.property_setter(sym, name)
        set_call = setter_call_c(
            f"{setter}(_w->state, {name})",
            property_declared_raise(prop, setter),
            fail="return NULL;",
        )
        out += f"""
static PyObject *
_fn_{backing}_set_{name}(PyObject *mod, PyObject *args)
{{
    (void)mod;
    PyObject *_cap_obj, *_value_obj;
    if (!PyArg_ParseTuple(args, "OO", &_cap_obj, &_value_obj)) return NULL;
{parse}    _wrap_t *_w = _get_wrap(_cap_obj);
    if (!_w) return NULL;
{set_call}    Py_RETURN_NONE;
}}
"""
    return out


# ── whole-file assembly ──────────────────────────────────────────────────────


def fn_members(cfg: dict, module: str) -> "list[tuple[str, str]]":
    """``(what, function)`` for every free function the module exposes.

    gh-2838. The one place a capsule row's name becomes a function: a
    method ``<backing>_<name>``, a property's ``<backing>_get_<name>`` and,
    when writable, ``<backing>_set_<name>``, beside the constructor and
    ``destroy``. Each is one C function ``_fn_<function>`` and one name in
    the module's method table, so two rows deriving one function collide in
    both; :func:`member_collisions` asks it, and :func:`_fn_list` is it
    without the labels.

    >>> cfg = {"module": {"m": {"kind": "capsule", "backing": "cb",
    ...     "methods": [{"name": "reset"}]}}}
    >>> fn_members(cfg, "m")
    [('the constructor', 'cb_create'), ("method 'reset'", 'cb_reset'), \
('destroy', 'cb_destroy')]
    """
    backing = C.capsule_backing(cfg, module)
    out = [("the constructor", f"{backing}_create")]
    out += [
        (f"method '{m['name']}'", f"{backing}_{m['name']}")
        for m in C.module_methods(cfg, module)
    ]
    out.append(("destroy", f"{backing}_destroy"))
    for p in C.module_properties(cfg, module):
        what = f"property '{p['name']}'"
        out.append((what, f"{backing}_get_{p['name']}"))
        if truthy(p.get("writable")):
            out.append((what, f"{backing}_set_{p['name']}"))
    return out


def member_collisions(cfg: dict, module: str) -> "list[str]":
    """Two different members of a capsule module deriving one function.

    gh-2838: a method ``get_gain`` beside a property ``gain`` is
    ``_fn_<backing>_get_gain`` twice. The same row twice is the list
    check's (gh-2804).

    >>> cfg = {"module": {"m": {"kind": "capsule", "backing": "cb",
    ...     "methods": [{"name": "get_gain"}],
    ...     "properties": [{"name": "gain", "type": "double"}]}}}
    >>> member_collisions(cfg, "m")[0][:68]
    "capsule module 'm': method 'get_gain' and property 'gain' both defin"
    """
    out: "list[str]" = []
    seen: "dict[str, str]" = {}
    told: "set[tuple[str, str]]" = set()
    for what, fn in fn_members(cfg, module):
        first = seen.setdefault(fn, what)
        if first == what or (first, what) in told:
            continue
        told.add((first, what))
        out.append(
            f"capsule module '{module}': {first} and {what} both define"
            f" the C function '_fn_{fn}'; the scaffold would not compile."
        )
    return out


def _fn_list(cfg: dict, module: str) -> list[str]:
    """Ordered free-function names the module exposes (for the method table)."""
    return [fn for _what, fn in fn_members(cfg, module)]


def render_ext(cfg: dict, module: str) -> str:
    """Render the full ``<module>_ext.c`` for a capsule module."""
    backing = C.capsule_backing(cfg, module)
    # gh-1685: the C symbols the binding calls, from the backing's C stem;
    # everything else below (header, capsule name, Python names) keeps the
    # FILE stem `backing`.
    sym = CSYM.backing_stem(cfg, backing)
    caps = C.capsule_name(cfg, module) or (
        f"{C.project_name(cfg)}.{module}.{backing}_state"
    )
    # The backing C API header; defaults to <backing>/<backing>_core.h but a
    # composed object may declare its API elsewhere (ddcr lives in ddc_core.h).
    header = cfg.get("module", {}).get(module, {}).get(
        "header"
    ) or INC.core_include(backing, cfg)
    init_params = C.module_init_params(cfg, module)

    parts: list[str] = []
    # gh-1583: the include of a jm header is spelled by the layout.
    _common_h = INC.include("clib_common.h", cfg)
    parts.append(f"""/*
 * {module}_ext.c — capsule extension for `{backing}` (generated by jm; gh-286).
 *
 * State is an opaque PyCapsule; the kernel bodies live in {backing}_core.c.
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#define NPY_NO_DEPRECATED_API NPY_1_7_API_VERSION
#include <numpy/arrayobject.h>
#include "{_common_h}"
{_coerce.TU_INCLUDES_C}
#include <stdlib.h>

#include "{header}"

{_coerce.TU_HELPERS_C}
static const char _CAPS[] = "{caps}";

typedef struct {{
    {sym}_state_t *state;
    int                destroyed;
{_inflight.struct_field()}}} _wrap_t;

static void
_wrap_destructor(PyObject *cap)
{{
    _wrap_t *w = (_wrap_t *)PyCapsule_GetPointer(cap, _CAPS);
    if (!w) return;
    if (!w->destroyed)
        {sym}_destroy(w->state);
{_inflight.free("w")}    free(w);
}}

static _wrap_t *
_get_wrap(PyObject *cap)
{{
    _wrap_t *w = (_wrap_t *)PyCapsule_GetPointer(cap, _CAPS);
    if (!w) return NULL;
    if (w->destroyed) {{
        PyErr_SetString(PyExc_RuntimeError,
                        "{backing}_state has already been destroyed");
        return NULL;
    }}
    return w;
}}
""")

    parts.append(_emit_create(backing, sym, init_params, module))
    for m in C.module_methods(cfg, module):
        if truthy(m.get("caller_out")) or m.get("arg_type"):
            parts.append(_emit_execute(backing, sym, m))
        else:
            parts.append(_emit_void_method(backing, sym, m))
    parts.append(_emit_destroy(backing, sym))
    for p in C.module_properties(cfg, module):
        parts.append(_emit_getset(backing, sym, p, module))

    # ── method table ──
    fn_names = _fn_list(cfg, module)
    rows = []
    for fn in fn_names:
        doc_c = _fn_doc_c(cfg, module, fn)
        rows.append(f'    {{"{fn}", _fn_{fn}, {FN_FLAGS},\n     {doc_c}}},')
    method_table = "\n".join(rows)

    parts.append(f"""static PyMethodDef _methods[] = {{
{method_table}
    {{NULL, NULL, 0, NULL}}
}};

static struct PyModuleDef _moduledef = {{
    PyModuleDef_HEAD_INIT, "{module}", {module_m_doc(cfg, module)}, -1, _methods,
    NULL, NULL, NULL, NULL
}};

PyMODINIT_FUNC
PyInit_{module}(void)
{{
    import_array();
{_capsule_init_body(cfg, module)}}}
""")
    return "\n".join(parts)


def _capsule_init_body(cfg: dict, module: str) -> str:
    """The tail of a capsule module's ``PyInit_``.

    A capsule module has no types to register, so its init has always been a
    one-liner and needs no module variable. gh-1117's rendezvous does need
    one — so the longer form appears ONLY when there is a rendezvous to emit,
    and every capsule module declaring no process-global core renders
    byte-identically to before. `jm status --check` compares generated files
    byte-for-byte, so the alternative would report drift in every existing
    capsule project in exchange for nothing.
    """
    rz = _procglobal.init_tail_c(cfg, module)
    if not rz:
        return "    return PyModule_Create(&_moduledef);\n"
    return (
        "    PyObject *m = PyModule_Create(&_moduledef);\n"
        "    if (!m) return NULL;\n" + rz + "    return m;\n"
    )


def _fn_doc_lines(cfg: dict, module: str, fn: str) -> list[str]:
    """Free function *fn*'s authored docstring, as the ``.pyi`` carries it.

    ``[]`` when the manifest documents nothing about it -- the stub then
    keeps its ``...`` body and the method table its `_fn_signature` line, so
    a capsule module with no ``doc`` renders byte-identically.

    gh-1499: every ``doc`` a capsule module accepts was read by nothing. A
    method's documents ``<backing>_<name>``; a property's documents both
    ``<backing>_get_<name>`` and the setter, which are the one property
    split in two; an init param's needs a ``Parameters`` section on
    ``<backing>_create``, so it takes the numpy render with the signature
    line as its summary. The runtime ``ml_doc`` is derived from these lines,
    so the two faces are one text.
    """
    from ._docstring import (
        authored_doc_lines,
        authored_docstring,
        render_numpy_doc,
    )

    backing = C.capsule_backing(cfg, module)
    mod = cfg.get("module", {}).get(module, {})
    if fn == f"{backing}_create":
        ips = list(mod.get("init_params", []))
        pdocs = {p["name"]: str(p["doc"]) for p in ips if p.get("doc")}
        if not pdocs:
            return []
        return render_numpy_doc(
            None,
            fn,
            [(p["name"], _pyi_scalar(p["type"])) for p in ips],
            "Any",
            override=_fn_signature(cfg, module, fn),
            param_docs=pdocs,
            indent=4,
        )
    doc = ""
    for m in C.module_methods(cfg, module):
        if fn == f"{backing}_{m['name']}":
            doc = str(m.get("doc") or "")
    for p in C.module_properties(cfg, module):
        if fn in (f"{backing}_get_{p['name']}", f"{backing}_set_{p['name']}"):
            doc = str(p.get("doc") or "")
        if fn == f"{backing}_set_{p['name']}" and truthy(p.get("writable")):
            # gh-2214: a setter that may refuse documents what it raises,
            # from the pair `_emit_getset` raises with.
            setter = CSYM.property_setter(
                CSYM.backing_stem(cfg, backing), p["name"]
            )
            raises = property_raises_doc(p, setter)
            if raises:
                return render_numpy_doc(
                    None, fn, [], "None",
                    override=_fn_signature(cfg, module, fn),
                    indent=4, authored_doc=doc, raises=raises,
                )  # fmt: skip
    lines = authored_doc_lines(doc)
    return authored_docstring(lines, 4) if lines else []


def _fn_doc_c(cfg: dict, module: str, fn: str) -> str:
    """*fn*'s ``ml_doc`` literal: its authored docstring, else the one-line
    signature the table has always carried (gh-1499)."""
    from ._docstring import docstring_body

    lines = _fn_doc_lines(cfg, module, fn)
    if not lines:
        return f'"{_fn_signature(cfg, module, fn)}"'
    return _build_ml_doc(docstring_body(lines, 4))


def _fn_signature(cfg: dict, module: str, fn: str) -> str:
    """A one-line ``name(args) -> ret`` docstring for the method table.

    Rich numpy docstrings are a follow-up (header-derived, like jm's other
    docstring synthesis); this keeps the generated table self-describing."""
    backing = C.capsule_backing(cfg, module)
    if fn == f"{backing}_create":
        params = ", ".join(p[0] for p in C.module_init_params(cfg, module))
        return f"{fn}({params}) -> state"
    if fn == f"{backing}_destroy":
        return f"{fn}(state) -> None"
    for m in C.module_methods(cfg, module):
        if fn == f"{backing}_{m['name']}":
            if m.get("arg_type"):
                return f"{fn}(state, x, out) -> ndarray"
            return f"{fn}(state) -> None"
    for p in C.module_properties(cfg, module):
        if fn == f"{backing}_get_{p['name']}":
            return f"{fn}(state) -> {p['type']}"
        if fn == f"{backing}_set_{p['name']}":
            return f"{fn}(state, {p['name']}) -> None"
    return f"{fn}(...)"


# ── CMakeLists.txt ───────────────────────────────────────────────────────────


def render_cmake(cfg: dict, module: str) -> str:
    """Render the ``native/src/<cname>/CMakeLists.txt`` for a capsule module.

    A capsule module owns no ``_core`` of its own — the backing kernel is one
    of its ``depends_on`` components. So the file is a single Python-extension
    target that links every ``link = true`` dependency's ``<name>_core`` plus
    ``extra_link_libs``, and (like every jm Python module) drops the built
    ``.so`` into the package directory and copies it next to the sources so an
    editable install resolves the import.
    """
    mp = C.module_paths(module)
    cname = mp.cname
    out_pkg = C.module_package_resolved(cfg, module)

    link_cores = C.dep_link_libs(C.capsule_depends_on(cfg, module))
    extra = C.capsule_extra_link_libs(cfg, module)
    link_lines = "".join(f"    {lib}\n" for lib in link_cores + extra)

    return R.with_extra_cmake(
        f"""if({_modplatforms.cmake_guard(cfg, module)})

# {cname} — capsule extension for `{C.capsule_backing(cfg, module)}` (gh-286).
# State is an opaque PyCapsule; the kernel bodies live in the backing _core.c.
# Generated by just-makeit from [module.{module}] — edit the manifest, not this.
{extension_cmake(module, link_lines, out_pkg, " " + INC.CMAKE_INC)}
endif()
""",
        cname,
    )


def extension_cmake(
    module: str, link_lines: str, out_pkg: str, inc: str
) -> str:
    """The extension target of a capsule, handle or composer module.

    The ONE spelling the three kinds share (gh-2863). The target is the
    module's cname -- the name ``_targets.emitted`` counts, unique across
    dotted ids -- and a nested module keeps its ``.so`` basename, the leaf,
    through ``OUTPUT_NAME``, as an object module does
    (``templates/cmake/CMakeLists_module.cmake``). Each kind used to name
    the target the leaf, so ``[module."dsp.win"]`` emitted a target
    ``win`` that the count called ``dsp_win``: a composer CLI named
    ``win`` passed the collision check and broke the configure, and two
    modules ``a.win`` / ``b.win`` were two targets of one name. A flat id
    renders as it always did.

    *link_lines* are the ``target_link_libraries`` rows (each indented and
    newline-terminated) and *inc* the include directories after
    ``PRIVATE``, leading space included.

    Examples
    --------
    >>> print(extension_cmake("dsp.win", "", "dsp/win", " inc"), end="")
    ... # doctest: +ELLIPSIS
    Python3_add_library(dsp_win MODULE WITH_SOABI dsp_win_ext.c)
    ...
    set_target_properties(dsp_win PROPERTIES
        OUTPUT_NAME win
        LIBRARY_OUTPUT_DIRECTORY "${PYTHON_PACKAGE_DIR}/dsp/win"
    ...
    """
    from ._context._modpath import make_module_ctx

    cname = C.module_paths(module).cname
    out_name = make_module_ctx(module)["module_output_name"]
    return f"""Python3_add_library({cname} MODULE WITH_SOABI {cname}_ext.c)
target_link_libraries({cname} PRIVATE
{link_lines}    Python3::NumPy)
target_include_directories({cname} PRIVATE{inc})
set_target_properties({cname} PROPERTIES{out_name}
    LIBRARY_OUTPUT_DIRECTORY "${{PYTHON_PACKAGE_DIR}}/{out_pkg}"
    RUNTIME_OUTPUT_DIRECTORY "${{PYTHON_PACKAGE_DIR}}/{out_pkg}")
add_custom_command(TARGET {cname} POST_BUILD
    COMMAND ${{CMAKE_COMMAND}} -E copy_if_different
        "$<TARGET_FILE:{cname}>"
        "${{PYTHON_PACKAGE_DIR}}/{out_pkg}/$<TARGET_FILE_NAME:{cname}>"
    VERBATIM
    COMMENT "Copy {cname} extension module")
"""


# ── .pyi type stub ───────────────────────────────────────────────────────────


#: The flags every function in a capsule module's method table registers
#: with: each wrapper parses with ``PyArg_ParseTuple``, so none takes a
#: keyword. :func:`_params` asks this, so the stub cannot disagree with it.
FN_FLAGS = "METH_VARARGS"


def _params(params: str) -> str:
    """A capsule function's ``.pyi`` parameter list, positional-only when its
    binding takes no keywords (gh-2212).

    Without the ``/`` a type checker accepts ``f(state=cap)``, which raises
    ``TypeError`` at runtime.

    Examples
    --------
    >>> _params("state: Any")
    'state: Any, /'
    >>> _params("")
    ''
    """
    from ._stubs import positional_only

    return positional_only(params, FN_FLAGS)


def _pyi_scalar(ptype: str) -> str:
    """Python annotation for a scalar C init-param / property type."""
    if ptype in ("float", "double", "long double"):
        return "float"
    if ptype == "bool":
        return "bool"
    return "int"


def render_pyi(cfg: dict, module: str) -> str:
    """Render a thin ``<leaf>.pyi`` for a capsule module.

    Signatures only: the create / execute / reset / destroy / get_ / set_ free
    functions over the opaque capsule handle. A function the manifest
    documents carries its ``doc`` as its docstring (gh-1499, `_fn_doc_lines`);
    the rest keep a ``...`` body, so an undocumented module is unchanged.
    """
    from ._stubs import _NUMPY_IMPORT_LINES, import_head

    backing = C.capsule_backing(cfg, module)
    init_params = C.module_init_params(cfg, module)

    lines = [
        f"# {C.module_paths(module).leaf}.pyi — type stubs for the {module} "
        "capsule extension.",
        "#",
        "# Generated by just-makeit (gh-286). State is held in an opaque",
        "# PyCapsule rather than a Python type; the handle is created by",
        f"# {backing}_create and consumed by the other {backing}_* functions.",
        "# The handle (a `state` argument) is an opaque PyCapsule, typed `Any`.",
        # gh-1499: `[module.X] doc`, the module's docstring; `render_ext`
        # puts the same text in `m_doc`.
        *module_docstring_lines(cfg, module),
        # gh-2571: the one layout every stub writer's imports take.
        *import_head(
            std=["from typing import Any"], third=_NUMPY_IMPORT_LINES
        ),
        "",
    ]

    def _def(fn: str, head: str) -> None:
        """``head ...`` -- or *head* over the function's authored docstring."""
        doc = _fn_doc_lines(cfg, module, fn)
        lines.extend([head, *doc] if doc else [f"{head} ..."])

    # The opaque capsule handle is `Any` — a named module-level alias (e.g.
    # `GADGETState = Any`) would read to stubtest as a runtime constant the C
    # extension never defines, so the `state` parameters are annotated `Any`
    # inline and the header comment above names what they carry.
    state_t = "Any"
    ctor_args = ", ".join(
        f"{n}: {_pyi_scalar(t)}" for (n, t, _d) in init_params
    )
    _def(
        f"{backing}_create",
        f"def {backing}_create({_params(ctor_args)}) -> {state_t}:",
    )

    for m in C.module_methods(cfg, module):
        name = m["name"]
        if m.get("arg_type"):
            _out_ann = T.array_param_annotation(
                m["return_type"], writable=True
            )
            _def(
                f"{backing}_{name}",
                # gh-1724: the declared dtypes, by the one helper; the
                # return is the ndarray view of `out`.
                f"def {backing}_{name}("
                + _params(
                    f"state: {state_t}, "
                    f"x: {T.array_param_annotation(m['arg_type'])}, "
                    f"out: {_out_ann}"
                )
                + ") -> NDArray[Any]:",
            )
        else:
            _def(
                f"{backing}_{name}",
                f"def {backing}_{name}({_params(f'state: {state_t}')})"
                " -> None:",
            )

    _def(
        f"{backing}_destroy",
        f"def {backing}_destroy({_params(f'state: {state_t}')}) -> None:",
    )

    for p in C.module_properties(cfg, module):
        pn, pt = p["name"], p["type"]
        _def(
            f"{backing}_get_{pn}",
            f"def {backing}_get_{pn}({_params(f'state: {state_t}')})"
            f" -> {_pyi_scalar(pt)}:",
        )
        if truthy(p.get("writable")):
            _def(
                f"{backing}_set_{pn}",
                f"def {backing}_set_{pn}("
                + _params(f"state: {state_t}, value: {_pyi_scalar(pt)}")
                + ") -> None:",
            )
    lines.append("")
    # gh-747: same door as every other `.pyi` producer. No capsule module in
    # doppler overflows today, so this is prevention rather than a fix —
    # which is exactly why it was the half most likely to be left out.
    from ._pyfmt import reflow_pyi
    from ._stubs import prune_stub_imports

    return reflow_pyi("\n".join(prune_stub_imports(lines)))


# ── materialization (driven by jm apply's _replay) ───────────────────────────


def materialize(cfg: dict, root: Path, module: str) -> None:
    """Write a capsule module's generated files into *root* (a project tree).

    Emits the binding ``<cname>_ext.c``, the module ``CMakeLists.txt``, and the
    ``.pyi`` stub, then wires ``add_subdirectory`` into the top ``CMakeLists.txt``
    under the ``# ── Modules`` sentinel. Mirrors ``_module.run`` for an
    object-group module, but for the capsule shape (no ``_core`` / no per-object
    scaffolding). Called from ``_apply._replay`` against the throwaway temp tree;
    ``jm apply`` then syncs the three glue files onto the real project.
    """
    from ._init import _write

    require_scope_names(arg_scopes(cfg, module))  # gh-1525
    pkg = C.project_name(cfg)
    mp = C.module_paths(module)
    out_pkg = C.module_package_resolved(cfg, module)

    _write(
        INC.src_path(root, mp.cname, cfg) / f"{mp.cname}_ext.c",
        render_ext(cfg, module),
    )
    _write(
        INC.src_path(root, mp.cname, cfg) / "CMakeLists.txt",
        render_cmake(cfg, module),
    )
    _write(
        root / "src" / pkg / out_pkg / f"{mp.leaf}.pyi",
        render_pyi(cfg, module),
    )

    # Wire the top CMakeLists add_subdirectory (Modules sentinel) through
    # _module.run's own writer. A capsule module owns no core, so no wiring
    # line; and the block lands where every writer of the section puts it
    # (gh-1985) -- this was one of three private copies that put it on top.
    from ._libwiring import MODULES_SENTINEL, splice_cmake_component

    splice_cmake_component(
        root, pkg, mp.cname, [], sentinel=MODULES_SENTINEL, owner=cfg
    )
