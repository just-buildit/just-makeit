"""
_handle.py — code generator for ``kind = "handle"`` modules (gh-306).

A handle module is the **intersection** of jm's two existing generators:

- the **capsule** generator (:mod:`_capsule`, gh-286) gives an opaque hand-C
  backing + lifecycle + numpy marshaling, but emits **free functions**;
- the **composer** generator (:mod:`_composer`, gh-287) emits a typed
  ``PyTypeObject`` (struct + ``tp_init`` + getsets + context-manager +
  idempotent close), but its state must be a jm-introspected struct.

``kind = "handle"`` = *capsule's opaque backing* + *composer's typed-class face*:
it emits one CPython class over an OPAQUE hand-C resource handle::

    w = Writer(path, file_type="raw", sample_type="cf32")   # __init__ -> *_open
    n = w.write(iq)                                          # numpy in -> size
    w.clip_fraction                                          # decoded-getter prop
    with Writer(path) as w: ...                              # RAII -> *_close

Almost everything is **reused** from the two generators: enum-string ↔ index
tables + ``_enumfind`` (composer SSOT), scalar format-char machinery
(:data:`_types._CTYPE_META`), numpy in/out marshaling (capsule), and the
context-manager + idempotent-close + ``tp_dealloc`` pattern (composer). The only
**genuinely new** C is the *decoded-getter property* (getter → out-struct →
named fields with enum / scale / expr transforms) and the *weak-symbol backend
guard*; everything else calls the reused helpers.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, NamedTuple, TYPE_CHECKING

from . import _borrow
from . import _capsule
from . import _coerce
from ._keys import truthy
from . import _gluedoc
from . import _inflight
from . import _config as C
from . import _csym as CSYM
from ._builtins import require_scope_names
from . import _modplatforms
from . import _render as R
from . import _enumc
from . import _context as Ctx
from . import _types as T
from . import _procglobal
from . import _incpath as INC
from ._stubs import positional_only
from ._context import _diagnostics
from ._context._methods import (
    set_state_check_c,
    set_state_size_c,
    validate_setter_error,
)
from ._context._modpath import module_docstring_lines, module_m_doc
from ._context._parse import _build_ml_doc
from ._context._types import kind_doc_default
from ._docstring import authored_c_doc, authored_doc_lines, authored_docstring
from ._docstring import defaulted_ann, docstring_literal
from ._context._parse import capsule_new_c as _capsule_new_c
from ._context._parse import (
    scalar_arg_c,
    scalar_parse_c,
    scalar_raw_locals,
)
from ._keys import is_set

if TYPE_CHECKING:
    from ._docstring import DoxyBlock

# ── small type helpers (reused from _capsule / _types) ───────────────────────


def _to_py(ctype: str, expr: str, where: str) -> str:
    """C expression converting a scalar C value to a new PyObject (reused)."""
    return _capsule._to_py(ctype, expr, where)


def _array_elem_npy(array_type: str) -> tuple[str, str]:
    """(C element type, NPY enum) for a ``T[]`` array type (reuses capsule)."""
    return _capsule._array_elem_npy(array_type)


# ── enum SSOT → C tables (reuses the composer's _enum_index contract) ─────────


def _enums_used(cfg: dict, module: str) -> list[str]:
    """Ordered, de-duplicated enum names referenced by a handle module — by
    every argument row it looks a choice up for (:func:`_lookup_args`) and
    any ``getters[].fields[].enum``. Mirrors the composer's ``_enums_used``
    (which scans the source/segment tables) for the handle field set, so we
    emit only the tables the type actually needs."""
    seen: list[str] = []
    for a in _lookup_args(cfg, module):
        e = a["enum"]
        if e not in seen:
            seen.append(e)
    for g in C.handle_getters(cfg, module):
        for f in g.get("fields", []):
            e = f.get("enum")
            if e and e not in seen:
                seen.append(e)
    return seen


def _lookup_args(cfg: dict, module: str) -> list[dict]:
    """Every argument row whose choice string a wrapper looks up (gh-1745):
    the ``create_args`` ``tp_init`` takes, each method's ``args`` and each
    factory's ``init_params`` (gh-2228).

    The one predicate for both halves: :func:`render_tp_init`,
    :func:`_method_arg` and :func:`_emit_factory` emit a `_enumc.validate_c`
    block for each of these rows they parse, and :func:`render_enum_tables`
    emits the ``_enumfind`` lookup only when there is one. A getter only
    decodes, so a handle whose enums are all on getters (doppler's
    ``wfm_plan``) used to carry a lookup nothing called -- and a method or
    factory arg reached none of it, so its call named an undeclared local.
    """
    rows = list(C.handle_create_args(cfg, module))
    for m in C.handle_methods(cfg, module):
        rows += m.get("args", [])
    for f in C.handle_factories(cfg, module):
        rows += f.get("init_params", [])
    return [a for a in rows if a.get("enum")]


def _decoded_enum(f: dict) -> str:
    """The ``[[enum]]`` a getter field's C int is decoded through, or ``""``.

    gh-1748, the mirror of :func:`_lookup_args`. The one predicate for both
    halves: :func:`_decode_field_stmts` emits `_enumc.decode_c` for a field
    it answers, and :func:`render_enum_tables` emits a constant-bound enum's
    ``_name`` reverse lookup only when some field does. An ``expr`` field
    returns its expression and decodes nothing, and a create-arg is only
    ever looked up.
    """
    return "" if f.get("expr") else f.get("enum") or ""


def render_enum_tables(cfg: dict, module: str) -> str:
    """Emit the per-enum ``_enum_<name>[]`` tables + the shared ``_enumfind``.

    One emitter with every other face (gh-1026) over the handle's own field
    set (:func:`_enums_used`) — the same lookup body and the same "order is
    the C int" table layout, which is what makes a choice mean one integer
    across every surface."""
    return _enumc.render_tables(
        _enums_used(cfg, module),
        C.enums(cfg),
        looked_up=[a["enum"] for a in _lookup_args(cfg, module)],
        decoded=_decoded_by_getters(cfg, module),
    )


def _decoded_by_getters(cfg: dict, module: str) -> "list[str]":
    """The enums some getter field decodes: the ones whose ``_name``
    lookup the tables carry, and :func:`members` lists."""
    return [
        _decoded_enum(f)
        for g in C.handle_getters(cfg, module)
        for f in g.get("fields", [])
        if _decoded_enum(f)
    ]


# ── stashed init scalars (referenced by decoded-getter exprs) ─────────────────


def _stash_inits(cfg: dict, module: str) -> list[tuple[str, str]]:
    """The init scalars an ``expr`` field references via ``self-><init>``.

    A decoded-getter ``expr`` may read a constructor value (``self->sample_type
    >= 2``); those must be stashed into the object struct in ``tp_init``. We
    stash every scalar/enum create-arg whose name appears in some ``expr`` — as
    ``(name, c_type)`` (enum args stash as ``int``)."""
    exprs = " ".join(
        f.get("expr", "")
        for g in C.handle_getters(cfg, module)
        for f in g.get("fields", [])
    )
    out: list[tuple[str, str]] = []
    for a in C.handle_create_args(cfg, module):
        n = a["name"]
        if a.get("type") in ("path", "string"):
            continue  # not a stashable scalar
        if f"self->{n}" in exprs:
            ctype = "int" if a.get("enum") else a["type"]
            out.append((n, ctype))
    return out


# ── tp_init (opaque create → handle; mirrors capsule create + composer init) ──


def _is_scalar_arg(a: dict) -> bool:
    """An arg that crosses as one C scalar: not a ``path``, ``bytes``,
    ``string`` or enum choice, each of which has its own coercion."""
    return a.get("type") not in ("path", "bytes", "string") and not a.get(
        "enum"
    )


def _arg_doc_default(a: dict) -> str:
    """What a create_arg's or method arg's ``Parameters`` entry says it
    defaults to: a scalar's value for Python or by its C name, anything
    else quoted (gh-2703, :func:`~._context._types.kind_doc_default`).

    >>> _arg_doc_default({"name": "by", "type": "int", "default": "STEP"})
    'STEP'
    >>> _arg_doc_default({"name": "mode", "type": "string", "default": "raw"})
    '``"raw"``'
    """
    return kind_doc_default(a, _is_scalar_arg(a))


def _scalar_arg(
    a: dict, where: str, fail: str, home: str = ""
) -> "tuple[str, str, str, str]":
    """``(decl, fmt, &addr, conversion)`` for one arg that crosses as a C
    scalar.

    Through the method face's one tuple-parse slot,
    ``_context/_parse.scalar_arg_c``: into the row's ``parse_type`` local,
    then narrowed after the parse with a range check, *fail* leaving the
    wrapper on a refusal. gh-1952 / gh-2144: every handle shape parsed a
    scalar straight into its declared type, so an ``int8_t`` or a ``bool``
    took the four bytes ``i`` / ``p`` write -- past the local -- and a value
    the type cannot hold wrapped.

    *where* names the table, ``handle module 'h' create_args``: a type that
    is not a scalar jm converts is refused naming the row, an array pointed
    at *home* (gh-2009).
    """
    d = a.get("default")
    ctype = C.kind_row_type(a, where)
    meta = _capsule.scalar_meta(ctype, f"{where} row '{a['name']}'", home)
    return scalar_arg_c(
        a["name"], ctype, "" if d is None else str(d), fail=fail, meta=meta
    )


def _arg_parse(
    a: dict, where: str, fail: str, home: str = ""
) -> "tuple[str, str, str, str]":
    """``(decl, fmt, &addr, conversion)`` for one create-arg or factory
    param, of any kind: a scalar through :func:`_scalar_arg`, a ``path``,
    ``bytes``, ``string`` or enum choice through its own coercion, which
    converts nothing after the parse."""
    if not _is_scalar_arg(a):
        return _arg_decl(a), _arg_fmt(a), _arg_addr(a), ""
    return _scalar_arg(a, where, fail, home)


def _parse_fail(args: list[dict], ret: str) -> str:
    """A range refusal's exit after the parse: release every path borrow
    the parse made (gh-219), then *ret*."""
    return (
        "".join(
            f"{_coerce.path_release(a['name'])} "
            for a in args
            if a.get("type") == "path"
        )
        + ret
    )


def _arg_decl(a: dict) -> str:
    """C local decl for one non-scalar create-arg, with its manifest default.

    A scalar's is :func:`_arg_parse`'s.
    """
    n = a["name"]
    if a.get("type") == "path":
        return "    " + _coerce.path_decl(n)
    if a.get("type") == "bytes":
        # gh-565: an opaque blob -> (const void *, size_t) via y#. Two locals;
        # no release (y# borrows the buffer for the call's duration).
        return "\n".join("    " + ln for ln in _coerce.bytes_decl(n))
    if a.get("type") == "string":
        # A borrowed const char * from PyArg "s" (NUL-terminated UTF-8). Like a
        # path but NOT an fspath — an in-memory string (e.g. a JSON spec). The
        # create_fn MUST copy/consume it before returning (borrowed, gh-219).
        return f"    const char *{n} = NULL;"
    # An enum choice: the string, validated to its index after the parse.
    default = a.get("default", "")
    return f'    const char *{n} = "{default}";'


def _arg_fmt(a: dict) -> str:
    """PyArg_ParseTupleAndKeywords format char for one non-scalar create-arg.

    A scalar's is :func:`_arg_parse`'s, which refuses a type that is not a
    scalar jm converts, naming the row (gh-2009).
    """
    if a.get("type") == "path":
        return _coerce.path_fmt()
    if a.get("type") == "bytes":
        return _coerce.bytes_fmt()  # gh-565: y#
    return "s"  # an enum choice or a string


def _arg_addr(a: dict) -> str:
    """The ``&target`` (or converter+target) PyArg address fragment."""
    n = a["name"]
    if a.get("type") == "path":
        return _coerce.path_addr(n)
    if a.get("type") == "bytes":
        return _coerce.bytes_addr(n)  # gh-565: &n, &n_len
    return f"&{n}"


def _create_call_arg(a: dict) -> str:
    """The expression passed to ``create_fn`` for one create-arg."""
    n = a["name"]
    if a.get("type") == "path":
        return _coerce.path_call_expr(n)
    if a.get("type") == "bytes":
        return _coerce.bytes_call_exprs(n)  # gh-565: two args (ptr, len)
    if a.get("enum"):
        return f"_arg_{n}"  # validated enum index local
    return n


def render_tp_init(cfg: dict, module: str) -> str:
    """Emit the handle's ``tp_init``: coerce ``create_args``, call ``create_fn``,
    run ``create_post`` setters, stash expr-referenced inits.

    Reuses the composer's keyword-``tp_init`` shape (all-optional ``|`` format,
    enum-string → index via ``_enumfind``) and the capsule's create skeleton
    (call backing ctor, NULL → error). New only at the path coercion (``O&`` +
    ``PyUnicode_FSConverter``) and the weak-symbol guard.

    **gh-219 UAF trap:** a ``path`` arg crosses as a borrowed ``PyBytes`` (from
    ``PyUnicode_FSConverter``); ``create_fn`` must COPY it (the hand-C
    ``*_open`` does — it ``fopen``s / dups the string), so we hold the bytes
    referenced across the call and ``Py_DECREF`` only AFTER ``create_fn``
    returns. We never hand the C side a buffer that outlives this borrow."""
    C.handle_backing(cfg, module)
    tname = C.handle_type_name(cfg, module)
    obj = f"{tname}Object"
    create_fn = C.handle_create_fn(cfg, module)
    init_fn = C.handle_init_fn(cfg, module)
    htype = C.handle_type(cfg, module)
    args = C.handle_create_args(cfg, module)
    opt_backend = C.handle_optional_backend(cfg, module)

    # gh-1131: joined into `{{{kwlist}, NULL}}`, an EMPTY list produced
    # `static char *kwlist[] = {, NULL};` -- not valid C, so a handle whose
    # `create_fn` takes no arguments generated a project that did not build.
    # A no-argument constructor is an ordinary shape (a clock, a default
    # device, a singleton session), and nothing caught it: every handle
    # fixture declared at least one create_arg, and `jm status` does not track
    # `_ext.c`, so the compiler was the first observer.
    kwlist = ", ".join(f'"{a["name"]}"' for a in args)
    if kwlist:
        kwlist += ", "
    # gh-178 review #6: a no-default create-arg is REQUIRED — it goes before the
    # `|`, not after. The old all-optional `|...` let `ZmqSink()` parse with a
    # NULL endpoint and crash. An arg is optional iff it carries a manifest
    # `default` (mirrors the module-fn / shape-(a) split). Required args must
    # precede optional ones in the manifest, same as a Python signature.
    fmt_parts: list[str] = []
    opt_started = False
    parts = [
        _arg_parse(
            a,
            f"handle module '{module}' create_args",
            _parse_fail(args, "return -1;"),
            _capsule.CTOR_ARRAY_HOME,
        )
        for a in args
    ]
    for a, (_d, f, _a, _c) in zip(args, parts):
        if a.get("default") is not None and not opt_started:
            fmt_parts.append("|")
            opt_started = True
        fmt_parts.append(f)
    fmt = "".join(fmt_parts)
    decls = "\n".join(d for d, _f, _a, _c in parts)
    addrs = ", ".join(ad for _d, _f, ad, _c in parts)
    # gh-2144: each scalar narrowed once the parse has filled it.
    narrow = "".join(f"{c}\n" for _d, _f, _a, c in parts if c)
    # gh-1131, the other half: with no args the call rendered as
    # `kwlist,\n            ))`, a dangling comma and an empty argument. The
    # whole parse is pointless for a no-argument constructor, so it collapses
    # to the one-line form CPython uses for exactly this case.
    parse_call = (
        f'    if (!PyArg_ParseTupleAndKeywords(args, kwds, "{fmt}", kwlist,\n'
        f"            {addrs})) {{"
        if args
        else '    if (!PyArg_ParseTupleAndKeywords(args, kwds, "", kwlist)) {'
    )

    # Weak-symbol backend guard (NEW): raise NotImplementedError when the
    # optional backing isn't linked on this platform.
    guard = ""
    if opt_backend:
        guard = f"""    if (&{opt_backend} == NULL || !{opt_backend}) {{
        PyErr_SetString(PyExc_NotImplementedError,
            "{tname}: backend `{opt_backend}` is not available "
            "on this platform");
        return -1;
    }}
"""

    # Enum args: validate the parsed string to its SSOT int (reused contract).
    enum_validate = []
    # gh-1026: `return -1`, not `return NULL` — this is a `tp_init`, where a
    # hard-coded NULL compiles and reports SUCCESS. The emitter takes the
    # failure statement for exactly that reason.
    _henums = C.enums(cfg)
    for a in (a for a in args if a.get("enum")):
        n, e = a["name"], a["enum"]
        enum_validate.append(
            _enumc.validate_c(
                n,
                e,
                _henums,
                fail="return -1;",
                cleanup=_init_fsfree(args),
            )
        )
    enum_validate_s = "\n".join(enum_validate)

    call_args = ", ".join(_create_call_arg(a) for a in args)
    # path borrows must be DECREF'd only after create_fn copies them (gh-219).
    fs_args = [a for a in args if a.get("type") == "path"]
    fs_decref = "".join(
        f"    {_coerce.path_release(a['name'])}\n" for a in fs_args
    )

    # create_post setters (optional `when` guard + verbatim-C `arg`).
    post = []
    for p in C.handle_create_post(cfg, module):
        body = (
            f"{p['fn']}(self->h, {p['arg']});"
            if "arg" in p
            else f"{p['fn']}(self->h);"
        )
        if p.get("when"):
            post.append(f"    if ({p['when']})\n        {body}")
        else:
            post.append(f"    {body}")
    post_s = "\n".join(post)

    # Stash expr-referenced init scalars into the object struct.
    stash = []
    for n, _ct in _stash_inits(cfg, module):
        src = (
            f"_arg_{n}"
            if any(a["name"] == n and a.get("enum") for a in args)
            else n
        )
        stash.append(f"    self->{n} = {src};")
    stash_s = "\n".join(stash)

    # Resolve every cache=true getter once into its stashed out-struct (read
    # after create_fn + create_post so it reflects the fully-built handle). The
    # cache=true getset then reads self->_g<i> instead of calling the getter.
    cache_s = _cache_fetch(cfg, module)

    parse_fail = f"{fs_decref}        return -1;"

    # gh-178 review #9: a second __init__() call on a live object would overwrite
    # self->h and leak the prior handle. Release it first (mirrors tp_dealloc)
    # now that args parsed and validated, i.e. we are committed to rebuilding.
    # On the first init tp_new left it closed, so this is a no-op.
    # gh-2272: and not under a GIL-free call still running on the old one.
    reinit_wait = (
        "        self->closed = 1;\n"
        + _inflight.wait("self", "self->closed = 0; return -1;")
        if any(truthy(m.get("nogil")) for m in C.handle_methods(cfg, module))
        else ""
    )
    # gh-2346: a handle whose pointer was lent cannot be rebuilt in place --
    # the teardown below would free the pointer a borrower still holds, and
    # there is one slot, so the old handle cannot be deferred to dealloc
    # either. Refused, releasing what the parse borrowed, as a failed parse
    # does.
    reinit_refuse = (
        "    if (self->lent) {\n"
        "        PyErr_SetString(PyExc_RuntimeError,\n"
        f'            "{tname}: its pointer was lent as a capsule; '
        'a second __init__ would free it under the borrower");\n'
        f"{fs_decref}        return -1;\n"
        "    }\n"
        if C.published_capsule(cfg, module)
        else ""
    )
    reinit = f"""{reinit_refuse}    if (!self->closed && self->h) {{
{reinit_wait}        {_destroy_silent(cfg, module)}
        self->h = NULL;
        self->closed = 1;
    }}
"""

    # Construct the handle: either create_fn (allocates + returns it) or, for an
    # init-in-place API (gh-315), jm mallocs sizeof(handle) and calls init_fn on
    # it. init_fn returns void, so the only failure to check is the malloc.
    if init_fn:
        construct = f"""    self->h = ({htype} *)malloc(sizeof({htype}));
{fs_decref}    if (!self->h) {{
        PyErr_NoMemory();
        return -1;
    }}
    {init_fn}(self->h{(", " + call_args) if call_args else ""});"""
    else:
        # gh-514: honour this module's declared create_error/create_error_message
        # instead of hardcoding RuntimeError. A handle module is the shape that
        # opens external resources — files, sockets, devices — so an open that
        # fails for a genuinely user-actionable reason (missing file, unknown
        # container, refused format) deserves better than a message naming an
        # internal C symbol. Undeclared keeps the historical text byte-for-byte.
        #
        # The path borrows are released by fs_decref above (gh-219: after
        # create_fn copied them), so this failure branch has nothing to free.
        _err_cat = C.handle_create_error(cfg, module)
        if _err_cat and _err_cat not in C.ERROR_CATEGORIES:
            supported = ", ".join(sorted(C.ERROR_CATEGORIES))
            raise ValueError(
                f"module '{module}': create_error '{_err_cat}' is not a"
                f" recognised exception. Supported: {supported}."
            )
        _fail_block = Ctx.make_errors_ctx(
            module,
            _err_cat,
            C.handle_create_error_message(cfg, module),
            create_fn=create_fn,
            handle_expr="self->h",
            undeclared_body=(
                f'        PyErr_SetString(PyExc_RuntimeError, "{create_fn}'
                ' failed");\n'
            ),
            csym=CSYM.stem(cfg, module),
        )["create_fail_block"].rstrip("\n")
        construct = f"""    self->h = {create_fn}({call_args});
{fs_decref}{_fail_block}"""

    return f"""static int
{tname}_init({obj} *self, PyObject *args, PyObject *kwds)
{{
{guard}    static char *kwlist[] = {{{kwlist}NULL}};
{decls}
{parse_call}
{parse_fail}
    }}
{narrow}{enum_validate_s}
{reinit}{construct}
    self->closed = 0;
{stash_s}
{post_s}
{cache_s}
    return 0;
}}
"""


def _destroy_silent(cfg: dict, module: str) -> str:
    """The teardown statement releasing a live handle — ``close_fn(self->h)``
    then, for an init-in-place handle (gh-315), ``free(self->h)``.

    The ``close_fn`` return value is discarded here: this drives ``tp_dealloc``
    and the re-``__init__`` teardown (gh-178 review #9), neither of which may
    raise. The status-checking variant lives inline in ``close()``
    (:func:`render_type`, gh-178 review #5)."""
    close_fn = C.handle_close_fn(cfg, module)
    if C.handle_init_fn(cfg, module):
        finalize = f"{close_fn}(self->h); " if close_fn else ""
        return f"{finalize}free(self->h);"
    return f"{close_fn}(self->h);"


def _init_fsfree(args: list[dict]) -> str:
    """Free path borrows on an enum-validation error inside tp_init."""
    fs = [a for a in args if a.get("type") == "path"]
    if not fs:
        return ""
    return "\n" + "".join(
        f"        {_coerce.path_release(a['name'])}" for a in fs
    )


# ── tp_methods (scalar / array-in / int-in→array-out; reuses capsule numpy) ───


def _method_kwargs(m: dict) -> bool:
    """True if a method parses with ``PyArg_ParseTupleAndKeywords`` and so
    registers as ``METH_VARARGS | METH_KEYWORDS`` (the 3-arg C signature).

    Mirrors the shape dispatch in :func:`_emit_method`:
      (a) scalar args → keywords (``track_clipping(on=True)``, #319);
      (b) array-in **with** trailing scalars → keywords (so ``send(iq, fs,
          fc=…)`` keeps its default, gh-178 review #6); a bare ``write(iq)``
          stays positional;
      (c) int-in → array-out and (d) array-in + writable-out → positional.
    A no-arg method is a plain ``METH_VARARGS`` stub."""
    margs = m.get("args", [])
    if not margs:
        return False
    returns = m.get("returns")
    if returns == "bytes":
        return (
            False  # (f) bytes-out: positional, like the array out_len_fn shape
        )
    arrays = [a for a in margs if str(a.get("type", "")).endswith("[]")]
    ret_arr = bool(returns) and str(returns).endswith("[]")
    if ret_arr and not arrays and m.get("out_len_fn"):
        return False  # (e) handle-length array-out
    if ret_arr and not arrays:
        # (c) count-in -> array-out. The bare count is positional; with
        # arguments after it (gh-2211) it parses with keywords, as (b) and
        # (d) do once they carry trailing scalars.
        return len(margs) > 1
    if any(truthy(a.get("writable")) for a in arrays) and ret_arr:
        # (d) array-in + writable array-out. Bare form is positional; with
        # trailing scalars (gh-582) it parses with keywords exactly as (b)
        # does. This MUST track _emit_method's (d) branch — registering the
        # 3-arg C signature as METH_VARARGS hands the kwargs pointer to
        # whatever the ABI put there.
        return len(arrays) != len(margs)
    if arrays:
        return len(arrays) != len(margs)  # (b) only when trailing scalars
    return True  # (a) scalar args


def _method_arg(
    a: dict, where: str, fail: str, enums: dict
) -> "tuple[str, str, str, str, str]":
    """``(decl, fmt, &addr, conversion, call)`` for one handle-method arg
    that is not an array: a ``string``, an enum choice or a C scalar.

    The one parse every method shape uses for these rows, so an ``enum``
    means the same thing on each. gh-2228: a method arg declaring ``enum``
    parsed as its declared ``int`` while the call passed ``_arg_<name>``,
    a local no shape declared, so the module did not compile. It now takes
    the choice string as a create-arg and a factory param do -- ``s``,
    validated by :func:`_enumc.validate_c` into ``_arg_<name>`` after the
    parse, the refusal naming the choices -- and *call* is that int.

    A ``string`` is a borrowed ``const char *`` (``s``) on every shape,
    valid for the call: shapes (e) and (f) took one and the rest refused
    it as an unknown scalar, so a ``read(n, tag)`` could not be declared
    (gh-2211 review).

    *fail* leaves the wrapper on a refusal; a scalar is
    :func:`_scalar_arg`'s, narrowed after the parse (gh-2144).
    """
    n = a["name"]
    if a.get("type") == "string":
        return _arg_decl(a), _arg_fmt(a), _arg_addr(a), "", n
    if a.get("enum"):
        check = _enumc.validate_c(n, a["enum"], enums, fail=fail)
        return _arg_decl(a), _arg_fmt(a), _arg_addr(a), check, f"_arg_{n}"
    d, f, ad, conv = _scalar_arg(a, where, fail)
    return d, f, ad, conv, n


def method_flags(m: dict) -> str:
    """The ``METH_*`` flags handle method *m* registers with: the one
    answer the method table and the ``.pyi``'s ``/`` both read (gh-2212).

    Examples
    --------
    >>> method_flags({"name": "op", "args": [{"name": "g", "type": "float"}]})
    'METH_VARARGS | METH_KEYWORDS'
    >>> method_flags({"name": "op", "args": [{"name": "x", "type": "float[]"}]})
    'METH_VARARGS'
    """
    if _method_kwargs(m):
        return "METH_VARARGS | METH_KEYWORDS"
    return "METH_VARARGS"


#: A factory parses with ``PyArg_ParseTuple`` (:func:`_emit_factory`); the
#: table registers this, and the ``.pyi`` asks it (gh-2212).
FACTORY_FLAGS = "METH_VARARGS"

#: ``set_state`` takes the blob as its one object; the table registers
#: this, and the ``.pyi`` asks it (gh-2212).
SET_STATE_FLAGS = "METH_O"


def _scalar_string_argparse(
    margs: list[dict], where: str, enums: dict
) -> tuple[str, str, list[str]]:
    """Positional parse of a handle method's scalar/``string`` args.

    Shared by the two ``out_len_fn`` shapes — (e) array-out and the (f)
    bytes-out below — so the arg marshaling can't drift between them. Returns
    ``(decls, parse, calls)``: C local declarations, the ``PyArg_ParseTuple``
    block (``(void)args;`` when there are none) with each scalar narrowed
    after it (:func:`_arg_parse`), and the names passed to the C call."""
    decls, fmt_parts, addrs, calls, narrow = "", [], [], [], ""
    for a in margs:
        d, f, ad, conv, call = _method_arg(a, where, "return NULL;", enums)
        decls += f"{d}\n"
        fmt_parts.append(f)
        addrs.append(ad)
        calls.append(call)
        narrow += f"{conv}\n" if conv else ""
    parse = (
        f'    if (!PyArg_ParseTuple(args, "{"".join(fmt_parts)}", '
        f"{', '.join(addrs)}))\n        return NULL;\n{narrow}"
        if margs
        else "    (void)args;\n"
    )
    return decls, parse, calls


def _array_args(m: dict) -> list:
    """The method's array arguments: the ``args`` rows typed ``T[]``."""
    return [
        a for a in m.get("args", []) if str(a.get("type", "")).endswith("[]")
    ]


def py_args(m: dict) -> list:
    """Method *m*'s ``args`` rows in the order its Python signature takes them.

    The one answer to what each parameter is called and where it sits. The
    binding parses in this order and its ``kwlist`` is these names; the
    ``.pyi`` signature, its one-line summary and both numpy ``Parameters``
    blocks list them in it (gh-2207). The stub used to build its own: shape
    (b)'s array was ``x`` whatever the manifest declared, so a stub over a
    binding taking ``iq=`` offered ``x=``, which raises ``TypeError``.

    An array leads, because a scalar after it may carry a default and a
    required parameter cannot follow an optional one: shape (b) takes the
    array then the scalars, and shape (d) the input, the caller's buffer,
    then the scalars (gh-582). Every other shape takes the rows as declared.
    The scalars keep their declared order, which is also their order in the
    C call.

    Examples
    --------
    >>> [a["name"] for a in py_args({"name": "send", "args": [
    ...     {"name": "fs", "type": "double"},
    ...     {"name": "iq", "type": "float _Complex[]"}]})]
    ['iq', 'fs']
    >>> [a["name"] for a in py_args({"name": "scale", "returns": "float[]",
    ...     "args": [{"name": "k", "type": "float"},
    ...              {"name": "out", "type": "float[]", "writable": True},
    ...              {"name": "x", "type": "float[]"}]})]
    ['x', 'out', 'k']
    """
    margs = list(m.get("args", []))
    arrays = _array_args(m)
    returns = m.get("returns")
    writable = [a for a in arrays if truthy(a.get("writable"))]
    if writable and returns and str(returns).endswith("[]"):
        lead = [a for a in arrays if not truthy(a.get("writable"))][
            :1
        ] + writable[:1]
    else:
        lead = arrays[:1]
    return lead + [a for a in margs if not any(a is b for b in lead)]


def _count_name(m: dict) -> str:
    """The count parameter of shape (c), ``read(n) -> ndarray``: the first
    declared argument, or ``n`` when the manifest declares none. Every
    argument after it passes through to C behind the count (gh-2211)."""
    margs = m.get("args", [])
    return str(margs[0]["name"]) if margs else "n"


def _data_return(returns: "str | None") -> bool:
    """Whether the C return is the payload's LENGTH rather than a value.

    An array or ``bytes`` result is sized by what the C call returns, so that
    return is consumed before anything else could read it, and no declaration
    can make it a status (gh-1118).
    """
    return returns == "bytes" or (
        bool(returns) and str(returns).endswith("[]")
    )


def raises_instead_of_returning(m: dict) -> bool:
    """Whether this handle method's binding returns ``None`` rather than its rc.

    One predicate for the emitter's shapes (a) and (b), the ``.pyi``'s return
    annotation and the C locals a binding declares (gh-1116). Those classify
    a method's shape independently — `_emit_method` from `array_in` /
    `out_len_fn` / `returns`, `render_pyi` from its own `arrays` / `ret_arr` /
    `writable_out` — and only the second ever asked about ``error``. It asked
    in ONE of its six branches, so the same declaration produced ``-> None``
    with an argument and ``-> <returns>`` without one, while both bindings
    raised and returned ``None``. A caller trusting the zero-arg stub writes
    ``if sink.send_eos() != 0:`` and takes the error branch on every success.

    An ``error`` declaration only converts the C return into a raise where
    that return is a **status**. The array and ``bytes`` results consume it
    as DATA, a length, so their rc is never a status, and `_check_error_decl`
    refuses the declaration there (gh-1118).

    An array ARGUMENT is the case only the manifest can settle. jm reads that
    return as a count, samples taken, unless the method declares
    ``status_return = true``, the object face's key and meaning: the ``int``
    is a status, 0 is success, and the binding raises on anything else and
    returns ``None`` (gh-2186). A ``send(iq, fs, fc)`` over a stream that can
    refuse a block is that shape.

    Examples
    --------
    >>> raises_instead_of_returning({"name": "op", "returns": "int"})
    False
    >>> raises_instead_of_returning(
    ...     {"name": "op", "returns": "int", "error": "OSError"})
    True
    >>> raises_instead_of_returning(
    ...     {"name": "op", "returns": "float[]", "error": "OSError"})
    False
    >>> raises_instead_of_returning(
    ...     {"name": "op", "returns": "int", "error": "OSError",
    ...      "args": [{"name": "x", "type": "float[]"}]})
    False
    >>> raises_instead_of_returning(
    ...     {"name": "op", "returns": "int", "error": "OSError",
    ...      "status_return": True,
    ...      "args": [{"name": "x", "type": "float[]"}]})
    True
    """
    if not (m.get("error") or truthy(m.get("status_return"))):
        return False
    if _data_return(m.get("returns")):
        return False
    return truthy(m.get("status_return")) or not _array_args(m)


def _check_error_decl(m: dict, name: str, returns: "str | None") -> None:
    """Refuse a status declaration this method's shape cannot honour.

    A status is declared by ``error``, by ``status_return``, or by both
    (gh-2186). Every check here used to live *after* the shape branches, and
    three of the six shapes reach their own ``return`` before that point —
    so on an array-in, array-out or ``bytes`` method an ``error`` was read,
    never validated and never used. Two consequences, both measured
    (gh-1118):

    - an **unrecognised exception name** was accepted in silence on exactly
      those three shapes, while being refused on the other three;
    - a recognised one declared an exception that *can never be raised*, since
      those bindings return their value and no status is ever checked.

    The second is the quieter defect and the reason this is a refusal rather
    than an implementation. For an array or ``bytes`` RESULT the C return is
    the payload **length** — samples written, bytes filled — so there is no
    separate rc to test. Honouring a status there is not a feature jm
    declined to build; it is not expressible.

    An array ARGUMENT is different: jm reads the return as a count, which is
    wrong for a send whose ``int`` says whether the block was taken.
    ``status_return = true`` says so, and the refusal of a bare ``error``
    there names it, because it is the spelling nobody meeting this message
    could guess (gh-2186). The key claims an integer to test against 0, so a
    non-integer ``returns`` under it is refused rather than compared.

    Hoisting the checks is the whole fix for the first consequence. `jm` was
    already claiming this contract in its own message — "error requires an
    `int` status return" — on the half of the shapes that happened to reach
    it.

    Raises
    ------
    Refusal
        Naming what consumes the return and the ways out: drop the key,
        declare ``status_return = true`` where the return can be a status, or
        move the check into a separate status method.
    """
    from ._report import Refusal

    declared = [k for k in ("error", "status_return") if is_set(m, k)]
    rows = _borrow.status_rows(m)
    if rows and not declared:
        # gh-2470: the rows map a STATUS; with neither key the return is a
        # value and nothing would read them -- accepted, they would be
        # recorded and dropped, the gh-1418 shape.
        raise Refusal(
            f"handle method '{name}': `status_errors` maps the status the C"
            " call returns, and this method returns no status. Declare"
            " `status_return = true` (or `error`) over an integer"
            " `returns`, or drop `status_errors`."
        )
    if not declared:
        return
    keys = " and ".join(f"`{k}`" for k in declared)
    err_cat = m.get("error")
    if err_cat and err_cat not in C.ERROR_CATEGORIES:
        supported = ", ".join(sorted(C.ERROR_CATEGORIES))
        raise Refusal(
            f"handle method '{name}': error '{err_cat}' is not a recognised"
            f" exception. Supported: {supported}."
        )
    if not returns:
        raise Refusal(
            f"handle method '{name}': {declared[0]} requires an `int` status"
            ' return (declare returns = "int").'
        )
    if _data_return(returns):
        what = (
            "the blob's length" if returns == "bytes" else "the output length"
        )
        raise Refusal(
            f"handle method '{name}': {keys} needs a status return to check,"
            f' but with returns = "{returns}" the C return is {what}. Drop'
            f" {keys}, or move the check into a separate status method."
        )
    if (
        truthy(m.get("status_return"))
        and T._CTYPE_META.get(str(returns), {}).get("kind") != "int"
    ):
        raise Refusal(
            f"handle method '{name}': `status_return` tests the C return"
            f' against 0, but returns = "{returns}" is not an integer.'
            " Declare the integer the C function returns"
            ' (returns = "int"), or drop `status_return`.'
        )
    if not raises_instead_of_returning(m):
        raise Refusal(
            f"handle method '{name}': `error` needs a status return to check,"
            f" but with the array argument '{_array_args(m)[0]['name']}' jm"
            " reads the C return as a count. If it is a status (0 ="
            " success), declare `status_return = true` on the method. Drop"
            " `error` if it is a count, or move the check into a separate"
            " status method."
        )
    # gh-2470: the rows' own rules, from the one validator every table face
    # shares. No message slots: a handle method's args are parsed into
    # shape-specific locals, so none is offered rather than one guessed.
    why = _borrow.rows_why_not(rows, f"handle method '{name}'", {})
    if why:
        raise Refusal(why)


def _bytes_len_locals(args: list) -> "frozenset[str]":
    """The ``<n>_len`` a ``bytes`` arg's ``y#`` parse declares beside it."""
    return frozenset(
        f"{a['name']}_len" for a in args if a.get("type") == "bytes"
    )


def _raw_locals(args: list) -> "frozenset[str]":
    """The ``<n>_raw`` a narrow scalar create-arg or factory param parses
    into (:func:`_arg_parse`, gh-2144)."""
    return scalar_raw_locals(
        (a["name"], a.get("type", "")) for a in args if _is_scalar_arg(a)
    )


def method_locals(m: dict) -> "frozenset[str]":
    """The unprefixed C identifiers :func:`_emit_method` declares beside a
    method's args, for the shape *m* takes (gh-1525).

    Follows the emitter's own dispatch, in its order. The shape's signature
    (``self``, ``args``, ``kwds``), its ``kwlist`` and every ``_``-prefixed
    local are the shared rule's already; so are an array arg's ``<x>_obj`` /
    ``<x>_arr``. What is left is the handful each shape spells without a
    prefix. ``tests/test_gh1525_kind_arg_local_names.py`` renders every
    shape and requires this to claim what the C declares.

    Examples
    --------
    >>> sorted(method_locals({"name": "pop", "returns": "float[]",
    ...                       "args": [{"name": "n", "type": "size_t"}]}))
    ['arr', 'dims', 'got', 'out']
    >>> sorted(method_locals({"name": "set", "args": [
    ...     {"name": "g", "type": "float"}]}))
    []
    """
    margs = list(m.get("args", []))
    returns = m.get("returns")
    ret_arr = bool(returns) and str(returns).endswith("[]")
    array_in = [a for a in margs if str(a.get("type", "")).endswith("[]")]
    # gh-2144: every shape but (c) parses a narrow scalar into `<n>_raw`
    # (:func:`_scalar_arg`). An enum arg parses its choice string instead
    # (gh-2228), into the `_arg_<n>` the shared rule's prefix covers.
    raw = scalar_raw_locals(
        (a["name"], a.get("type", "")) for a in margs if not a.get("enum")
    )
    if m.get("out_len_fn") and ret_arr and not array_in:
        return raw | {"arr"}  # (e)
    if m.get("out_len_fn") and returns == "bytes":
        return raw  # (f)
    if ret_arr and not array_in:
        # (c): the count parses as `Py_ssize_t`, the arguments after it
        # (gh-2211) as every other shape's scalars do.
        return scalar_raw_locals(
            (a["name"], a.get("type", ""))
            for a in margs[1:]
            if not a.get("enum")
        ) | frozenset({"dims", "arr", "out", "got"})
    if ret_arr and any(truthy(a.get("writable")) for a in array_in):
        return raw | frozenset(  # (d)
            {
                "n_in",
                "max_out",
                "in_data",
                "out_data",
                "n_out",
                "stop",
                "slice",
                "view",
            }
        )
    # A status raise keeps its rc in `_rc`, under the shared rule's prefix.
    status = raises_instead_of_returning(m)
    result = raw | (
        frozenset({"r"}) if returns and not status else frozenset()
    )
    if array_in:
        return result | {"x_obj", "x_arr", "n_in", "in_data"}  # (b)
    return raw if m.get("error") else result  # (a)


def arg_scopes(
    cfg: dict, module: str
) -> "list[tuple[str, str, list, frozenset[str]]]":
    """Every generated wrapper whose C locals a manifest name becomes.

    ``(owner, C function, params, declares)``: the constructor's
    ``create_args``, each method's ``args`` and each factory's
    ``init_params``, with the identifiers that one wrapper declares beside
    them. The arguments :func:`~just_makeit._builtins.require_param_names`
    takes, plus the function they describe, so
    ``tests/test_gh1525_kind_arg_local_names.py`` can hold *declares* to the
    rendered C.
    """
    tname = C.handle_type_name(cfg, module)
    leaf = C.module_paths(module).leaf
    args = C.handle_create_args(cfg, module)
    scopes = [
        (
            f"handle module '{module}' create_args",
            f"{tname}_init",
            args,
            _bytes_len_locals(args) | _raw_locals(args),
        )
    ]
    for m in C.handle_methods(cfg, module):
        scopes.append(
            (
                f"handle module '{module}' method '{m['name']}'",
                f"{tname}_{m['name']}",
                list(m.get("args", [])),
                method_locals(m),
            )
        )
    for f in C.handle_factories(cfg, module):
        ips = list(f.get("init_params", []))
        scopes.append(
            (
                f"handle module '{module}' factory '{f['name']}'",
                f"{leaf}_{f['name']}",
                ips,
                _bytes_len_locals(ips) | _raw_locals(ips),
            )
        )
    return scopes


def members(
    cfg: dict, module: str
) -> "list[tuple[str, str | None, str | None, str]]":
    """Every C function and Python member a handle module's rows derive.

    gh-2838. ``(what, C function, Python member, scope)`` per member, where
    *what* names the row for a message (``method 'pop'``). The one place a
    row's name becomes a C function (``<Type>_<name>`` for a method,
    ``<Type>_get_<name>`` / ``<Type>_set_<name>`` for a getter field,
    ``<leaf>_<name>`` for a factory) beside the ones jm writes for itself
    (``<Type>_close``, the context-manager and state-blob members, the
    ``_capsule`` getter, the two tables). *scope* is ``"type"`` for a member
    of the class and ``"module"`` for a module function; a name is a
    collision only inside one scope. The C function or the Python member is
    ``None`` where the row has none.

    ``tests/test_gh2838_member_collisions.py`` derives the set from the
    rendered C and requires every function the render defines to be here.

    >>> cfg = {"module": {"h": {"kind": "handle", "type_name": "Ring",
    ...     "methods": [{"name": "pop"}]}}}
    >>> [m[:3] for m in members(cfg, "h")][2:4]
    [("method 'pop'", 'Ring_pop', 'pop'), ('the generated close()', 'Ring_close', 'close')]
    """
    from ._csym import property_getter, property_setter

    tname = C.handle_type_name(cfg, module)
    leaf = C.module_paths(module).leaf
    # gh-2908: the type is its struct, its type object and a module
    # attribute, as each factory is one.
    what = f"the generated {tname} type"
    out: "list[tuple[str, str | None, str | None, str]]" = [
        (what, f"{tname}Object", None, "type"),
        (what, f"{tname}Type", tname, "module"),
    ]
    for m in C.handle_methods(cfg, module):
        if isinstance(m, dict):
            n = m.get("name")
            out.append((f"method '{n}'", f"{tname}_{n}", str(n), "type"))
    out += [
        ("the generated close()", f"{tname}_close", "close", "type"),
        ("the generated tp_new", f"{tname}_new", None, "type"),
        ("the generated tp_init", f"{tname}_init", None, "type"),
        ("the generated tp_dealloc", f"{tname}_dealloc", None, "type"),
        ("the method table", f"{tname}_methods", None, "type"),
        ("the getset table", f"{tname}_getset", None, "type"),
    ]
    if C.handle_context(cfg, module):
        out += [
            ("the generated __enter__", f"{tname}_enter", "__enter__", "type"),
            ("the generated __exit__", f"{tname}_exit", "__exit__", "type"),
        ]
    if C.is_serializable(cfg, module):
        out += [
            (f"the generated {s}()", f"{tname}_{s}", s, "type")
            for s in ("state_bytes", "get_state", "set_state")
        ]
    if C.published_capsule(cfg, module):
        out.append(
            (
                "the generated _capsule",
                f"{tname}_get__capsule",
                "_capsule",
                "type",
            )
        )
    for g in C.handle_getters(cfg, module):
        if not isinstance(g, dict):
            continue
        for f in g.get("fields") or []:
            if not isinstance(f, dict):
                continue
            n = f.get("name")
            what = f"getter field '{n}'"
            out.append((what, property_getter(tname, n), str(n), "type"))
            if f.get("writable_fn"):
                out.append((what, property_setter(tname, n), None, "type"))
    # The enum tables, named for the enum (gh-2926).
    for e, table in _enumc.table_names(
        _enums_used(cfg, module),
        C.enums(cfg),
        decoded=_decoded_by_getters(cfg, module),
    ):
        out.append((f"enum '{e}'", table, None, "module"))
    for f in C.handle_factories(cfg, module):
        if isinstance(f, dict):
            n = f.get("name")
            out.append((f"factory '{n}'", f"{leaf}_{n}", str(n), "module"))
    if C.handle_factories(cfg, module):
        out.append(("the function table", f"{leaf}_functions", None, "module"))
    return out


def member_collisions(cfg: dict, module: str) -> "list[str]":
    """Two different members of one handle module that share a name.

    gh-2838. ``duplicate_row_errors`` sees a name twice in ONE list; the
    members of a handle come from several (``methods``, every ``getters``
    table, ``factories``) and from what jm writes itself, and they meet in
    one C translation unit and one type dict. A method ``get_used`` beside
    a getter field ``used`` defines ``<Type>_get_used`` twice, and a method
    ``used`` beside the field is one Python name two ways, the second
    silently replacing the first. Checked over :func:`members` -- the
    derived C functions and Python members -- so a pair of lists is not a
    case of its own. The same row twice is left to the list check.

    >>> cfg = {"module": {"h": {"kind": "handle", "type_name": "Ring",
    ...     "methods": [{"name": "get_used"}],
    ...     "getters": [{"fn": "f", "out": "s_t",
    ...                  "fields": [{"name": "used"}]}]}}}
    >>> member_collisions(cfg, "h")[0][:73]
    "handle module 'h': method 'get_used' and getter field 'used' both define "
    """
    who = f"handle module '{module}'"
    out: "list[str]" = []
    seen: "dict[tuple[str, str], str]" = {}
    told: "set[tuple[str, str]]" = set()
    for what, fn, py, scope in members(cfg, module):
        for kind, key, shown in (
            ("C function", fn, f"'{fn}'"),
            ("Python member", py, f"'{py}'"),
        ):
            if key is None:
                continue
            slot = (kind, f"{scope}:{key}")
            first = seen.setdefault(slot, what)
            # One finding per pair: a method named for jm's own `close`
            # clashes in C and in Python, and says so once.
            if first == what or (first, what) in told:
                continue
            told.add((first, what))
            out.append(
                f"{who}: {first} and {what} both define the {kind}"
                f" {shown}; "
                + (
                    "the scaffold would not compile."
                    if kind == "C function"
                    else "the second silently replaces the first."
                )
            )
    return out


#: A handle ``set_state``'s one-line doc, on both faces (gh-403).
SET_STATE_SUMMARY = "Restore mutable state from a get_state() blob."


def set_state_doc(rows: "list[dict]", runtime: bool = False) -> list[str]:
    """A handle ``set_state``'s numpy doc under a status table (gh-2470).

    Only with *rows*: without them both faces keep the one-line summary,
    byte for byte. The ``Raises`` entries are the object face's
    (`_context._methods.set_state_raises_doc`), so the two faces of one
    ``set_state`` document the same classes. *runtime* picks the ``__doc__``
    renderer over the ``.pyi`` one, which share their sections.

    Examples
    --------
    >>> rows = [{"status": "E_NOMEM", "error": "MemoryError"}]
    >>> any("MemoryError" in ln for ln in set_state_doc(rows, runtime=True))
    True
    """
    from ._context._methods import set_state_raises_doc
    from ._docstring import render_numpy_doc, render_runtime_doc

    render = render_runtime_doc if runtime else render_numpy_doc
    return render(
        None,
        "set_state",
        [("blob", "bytes")],
        "None",
        override=SET_STATE_SUMMARY,
        authored_doc=SET_STATE_SUMMARY,
        param_fallback="A get_state() blob from this type.",
        raises=set_state_raises_doc(rows),
    )


def _status_call_c(
    m: dict,
    call: str,
    gil_open: str,
    gil_close: "Callable[[str], str]",
    release: str,
) -> str:
    """The C that makes a status call, raises on a non-zero rc, else ``None``.

    Shared by shape (a) and, under ``status_return``, shape (b) (gh-2186), so
    the two cannot raise differently. *call* is the C call expression;
    *release* frees what the arguments borrowed — a path's ``fsencode``, an
    array's reference — after the call and before the raise can return.

    gh-1111: the raise itself is `_context._diagnostics._rc_raise_c`, the same
    emitter the object face uses -- so `error_message` is honoured here too,
    and the author's prose reaches PyErr_Format as an ARGUMENT rather than as
    the format string. The hand-written copy this replaced spliced `fn` into
    the format directly, which dropped the message and would turn a `%` in
    ordinary prose into a live conversion with no vararg behind it the moment
    the message was read at all.
    """
    _cat, _msg = _diagnostics.handle_declared_raise(m)
    # gh-2407: under `why` the C function takes a trailing
    # `const char **why` -- `append_why`, the object face's rule -- and the
    # row or the method's raise reads the sentence it wrote. Declared ahead
    # of the released block, so the sentence is read with the GIL held.
    why = _diagnostics.method_why(m)
    decl = f"    {_diagnostics.WHY_DECL}\n" if why else ""
    if why:
        call = _diagnostics.append_why(call, m["fn"], _diagnostics.WHY_C_ARG)
    # gh-2470: a declared row raises first; the rest fall out of the switch
    # into the method's own raise. Named for `fn`, as that raise is.
    _rows = _borrow.status_switch_c(_borrow.status_rows(m), m["fn"], {}, why)
    return f"""    {m["returns"]} _rc;
{decl}{gil_open}    _rc = {call};
{gil_close(" ".join(release.split()))}{release}    if (_rc != 0) {{
{_rows}{_diagnostics._rc_raise_c(_cat, _msg, why=why)}    }}
    Py_RETURN_NONE;"""


def _emit_method(cfg: dict, module: str, m: dict) -> str:
    """Emit one handle method calling ``fn(self->h, …)``.

    Four shapes (the doppler archetype):
      (a) scalar(s) → scalar return — ``track_clipping(on) -> None``;
      (b) array-in (+ optional trailing scalars) → scalar return — ``write(iq)
          -> size_t`` and ``send(iq, fs, fc) -> None`` (reuses the capsule
          ``PyArray_FROM_OTF`` input marshaling; the scalars parse after the
          array and pass straight through to ``fn(h, in_data, n_in, …)``, #308;
          under ``status_return`` the ``int`` is a status that raises,
          gh-2186);
      (c) int-in → array-out — ``read(n) -> ndarray`` (allocates an out array of
          size n, calls ``fn(h, out, n) -> actual``, returns an INDEPENDENT
          numpy-owned array trimmed to ``actual`` — never a dangling view; the
          gh-219 grow-on-demand fix shape);
      (d) array-in + writable array-out → array view — ``execute(x, out)``
          (marshals a borrowed input and a writable exact-dtype output, calls
          ``fn(h, in, n_in, out, max_out) -> n_out``, returns the zero-copy
          ``out[:n_out]``; mirrors the capsule ``_emit_execute``, #311)."""
    tname = C.handle_type_name(cfg, module)
    obj = f"{tname}Object"
    name, fn = m["name"], m["fn"]
    margs = list(m.get("args", []))
    returns = m.get("returns")
    nogil = truthy(m.get("nogil"))
    # gh-2272: counted, so close() waits for a released call to finish.
    gil_open = _inflight.opening("self") if nogil else ""

    def gil_close(release: str) -> str:
        """The region's end, and a pending Python error's way out (gh-3174)."""
        return _inflight.closing("self", release=release) if nogil else ""

    closed_guard = f"""    if (self->closed) {{
        PyErr_SetString(PyExc_RuntimeError, "{tname} is closed");
        return NULL;
    }}"""

    def _again(release: str) -> str:
        """The closed guard again, after the last conversion (gh-2380).

        Converting an argument runs Python (an ``__array__``) that can
        ``close()`` this handle, after ``closed_guard`` looked.
        """
        return _inflight.recheck(
            "self", "k(self->h)", release, f"{tname} is closed"
        )

    array_in = [a for a in margs if str(a.get("type", "")).endswith("[]")]
    # gh-2009: how a refusal names this method's argument rows and return.
    args_where = f"handle module '{module}' method '{name}' args"
    returns_where = f"handle module '{module}' method '{name}' returns"
    # gh-2228: an enum arg's choices, for `_method_arg` on every shape.
    enums = C.enums(cfg)

    _check_error_decl(m, name, returns)

    # (e) scalar/string args → HANDLE-length array-out. When a method returns an
    # array, takes no input array, and declares `out_len_fn`, the output length
    # comes from the handle (not from an arg): allocate `out_len_fn(self->h)`,
    # parse the declared args (scalars and/or a `string`), call
    # `fn(self->h, args…, out)`, and trim to the returned count (an independent
    # numpy-owned array — gh-219). Serves both `render(overrides_json)->cf32[]`
    # (one string arg) and the scalar fast-path `at(snr, seed)->cf32[]`.
    # Positional (METH_VARARGS) — _method_kwargs() returns False for it.
    out_len_fn = m.get("out_len_fn")
    if returns == "bytes" and not out_len_fn:
        raise ValueError(
            f"handle method '{name}': returns = \"bytes\" requires an"
            " 'out_len_fn' (a `size_t <fn>(const <handle>*)` that sizes the"
            " blob before it is filled)."
        )
    if returns and str(returns).endswith("[]") and not array_in and out_len_fn:
        out_elem, out_npy = _array_elem_npy(returns)
        decls, parse, calls = _scalar_string_argparse(margs, args_where, enums)
        call_args = "".join(f", {c}" for c in calls)
        # gh-1710: `out_len_fn` returns a size_t; cast straight to npy_intp
        # a value past NPY_MAX_INTP wrapped to a negative dimension.
        _n_decl = _coerce.output_size_c(
            "_n", f"{out_len_fn}(self->h)", f"{tname}.{name}"
        )
        # gh-1716: `_got` becomes the dimension of an `_n`-element array.
        _got_guard = _coerce.returned_count_c(
            "_got", "_n", f"{tname}.{name}", "Py_DECREF(arr);"
        )
        return f"""static PyObject *
{tname}_{name}({obj} *self, PyObject *args)
{{
{decls}{parse}{closed_guard}
{_n_decl}    PyObject *arr = PyArray_SimpleNew(1, &_n, {out_npy});
    if (!arr) return NULL;
    {out_elem} *_out = ({out_elem} *)PyArray_DATA((PyArrayObject *)arr);
    size_t _got;
{gil_open}    _got = {fn}(self->h{call_args}, _out);
{gil_close("Py_DECREF(arr);")}{_got_guard}    PyArray_DIMS((PyArrayObject *)arr)[0] = (npy_intp)_got; /* trim */
    return arr;
}}
"""

    # (f) scalar/string args → HANDLE-length `bytes` (gh-565). The write half of
    # Plan save/restore: `size_t save_bytes(const h*)` sizes the blob, a temp
    # buffer is filled by `size_t save(const h*, args…, void *out)`, and the
    # result is COPIED into an immutable `bytes` — no aliasing, so none of the
    # array shapes' deferred-free / view machinery applies. Positional
    # (METH_VARARGS) — _method_kwargs() returns False for a bytes return.
    if returns == "bytes" and out_len_fn:
        decls, parse, calls = _scalar_string_argparse(margs, args_where, enums)
        call_args = "".join(f", {c}" for c in calls)
        # gh-1716: `_got` bytes are copied out of an `_n`-byte buffer.
        _got_guard = _coerce.returned_count_c(
            "_got", "_n", f"{tname}.{name}", "PyMem_Free(_buf);"
        )
        return f"""static PyObject *
{tname}_{name}({obj} *self, PyObject *args)
{{
{decls}{parse}{closed_guard}
    size_t _n = (size_t){out_len_fn}(self->h);
    char *_buf = (char *)PyMem_Malloc(_n ? _n : 1);
    if (!_buf) return PyErr_NoMemory();
    size_t _got;
{gil_open}    _got = {fn}(self->h{call_args}, _buf);
{gil_close("PyMem_Free(_buf);")}{_got_guard}    PyObject *_r = PyBytes_FromStringAndSize(_buf, (Py_ssize_t)_got);
    PyMem_Free(_buf);
    return _r;
}}
"""

    # (c) count-in → array-out: an array return sized by its first argument.
    # gh-2211: every argument declared after the count passes through to C
    # behind it, `fn(h, out, n, <args>)` -- the order (b) threads its
    # scalars in after `n_in`. The shape parsed the count alone and dropped
    # the rest, so a `read(n, gain)` accepted `gain` and never used it.
    if returns and str(returns).endswith("[]") and not array_in:
        out_elem, out_npy = _array_elem_npy(returns)
        cnt = _count_name(m)
        # gh-1716: `got` becomes the dimension of a `cnt`-element array.
        _got_guard = _coerce.returned_count_c(
            "got", cnt, f"{tname}.{name}", "Py_DECREF(arr);"
        )
        rest = margs[1:]
        if margs and (
            margs[0].get("enum") or margs[0].get("type") == "string"
        ):
            from ._report import Refusal

            # gh-2228: every other arg takes its enum's choice string, or a
            # `string` as text; the count sizes the result, so text has
            # nothing to size it by.
            what = (
                f"enum '{margs[0]['enum']}'"
                if margs[0].get("enum")
                else "a string"
            )
            raise Refusal(
                f"handle method '{name}': its first argument"
                f" '{cnt}' is the count the array result is sized by, so"
                f" it cannot take {what}. Declare the count first, then"
                " that argument after it."
            )
        if rest:
            c_decls, c_fmt, c_addrs, c_narrow = "", ["n"], "", ""
            c_opt = False
            for s in rest:
                # gh-2144: at the row's width, narrowed after the parse.
                sd, sf, sa, sc, _ = _method_arg(
                    s, args_where, "return NULL;", enums
                )
                c_decls += f"{sd}\n"
                if s.get("default") is not None and not c_opt:
                    c_fmt.append("|")
                    c_opt = True
                c_fmt.append(sf)
                c_addrs += f", {sa}"
                c_narrow += f"{sc}\n" if sc else ""
            c_kwlist = ", ".join(f'"{a["name"]}"' for a in margs)
            c_sig = (
                f"{tname}_{name}({obj} *self, PyObject *args, PyObject *kwds)"
            )
            c_parse = (
                f"    static char *kwlist[] = {{{c_kwlist}, NULL}};\n"
                f"    Py_ssize_t {cnt};\n{c_decls}"
                f"    if (!PyArg_ParseTupleAndKeywords(args, kwds,"
                f' "{"".join(c_fmt)}", kwlist,\n'
                f"            &{cnt}{c_addrs}))\n"
                f"        return NULL;\n{c_narrow}"
            )
        else:
            c_sig = f"{tname}_{name}({obj} *self, PyObject *args)"
            c_parse = (
                f"    Py_ssize_t {cnt};\n"
                f'    if (!PyArg_ParseTuple(args, "n", &{cnt})) return NULL;\n'
            )
        c_call = "".join(f", {_create_call_arg(s)}" for s in rest)
        return f"""static PyObject *
{c_sig}
{{
{c_parse}{closed_guard}
    if ({cnt} < 0) {{
        PyErr_SetString(PyExc_ValueError, "count must be >= 0");
        return NULL;
    }}
    npy_intp dims[] = {{{cnt}}};
    /* Independent numpy-owned array — never a view into a grow-on-demand
     * buffer (gh-219): the returned array owns its data outright. */
    PyObject *arr = PyArray_SimpleNew(1, dims, {out_npy});
    if (!arr) return NULL;
    {out_elem} *out = ({out_elem} *)PyArray_DATA((PyArrayObject *)arr);
    size_t got;
{gil_open}    got = {fn}(self->h, out, (size_t){cnt}{c_call});
{gil_close("Py_DECREF(arr);")}{_got_guard}    PyArray_DIMS((PyArrayObject *)arr)[0] = (npy_intp)got; /* trim */
    return arr;
}}
"""

    # (d) array-in (+ optional trailing scalars) + writable array-out →
    # out[:n_out] view (#311, scalars #582). A writable array arg + an array
    # return marks a caller-buffer execute: marshal a borrowed input and a
    # writable exact-dtype output (no silent cast — a cast would write into a
    # temp copy, not the caller's buffer), call
    # fn(h, in, n_in, <scalars>, out, max_out), and return the zero-copy view
    # out[:n_out], which pins the caller's array (gh-219). Mirrors capsule
    # _emit_execute.
    #
    # gh-582: a control-port variant of an existing (d) method — a streaming
    # block plus a couple of loop controls — is the block form of a shape that
    # already existed, so the missing scalars were a gap rather than a decision.
    writable_out = [a for a in array_in if truthy(a.get("writable"))]
    if writable_out and returns and str(returns).endswith("[]"):
        ins = [a for a in array_in if not truthy(a.get("writable"))]
        if len(writable_out) > 1 or len(ins) != 1:
            raise NotImplementedError(
                f"handle method '{name}': shape (d) takes exactly one input "
                "array and one writable output array"
            )
        # gh-582: trailing scalars, the same feature shape (b) got in gh-308.
        # Everything that is neither the input nor the output array, in DECLARED
        # order — the Python signature follows the manifest, and the C call
        # threads them between n_in and out_data, which is where the natural C
        # signature puts them:
        #   fn(h, in, n_in, <scalars>, out, max_out)
        # gh-2207: `py_args` is that order, and the stub's.
        a, o, *d_others = py_args(m)
        xn, on = a["name"], o["name"]
        in_elem, in_npy = _array_elem_npy(a["type"])
        out_elem, out_npy = _array_elem_npy(o["type"])
        if any(str(s.get("type", "")).endswith("[]") for s in d_others):
            raise NotImplementedError(
                f"handle method '{name}': shape (d) takes exactly one input "
                "array and one writable output array"
            )
        d_scal_call = "".join(f", {_create_call_arg(s)}" for s in d_others)
        # With no scalars the parse stays the historical positional "OO", so
        # every existing (d) method's generated C is byte-identical. With
        # scalars it becomes keyword-capable exactly as (b) is, `|` splitting
        # off any defaults.
        #
        # The PYTHON order is (x, out, scalars…) even though the C order is
        # (in, n_in, scalars, out, max_out). Two reasons, both about the
        # Python side:
        #   * `out` is required and a scalar may carry a default. Python cannot
        #     express a required parameter after an optional one positionally,
        #     and PyArg's `|` makes *everything* after it optional — declaring
        #     out last would let `f(x, ctrl)` parse with `out` never assigned.
        #   * it keeps `scale_ctrl(x, out, …)` a strict extension of the
        #     existing `scale(x, out)`: adding a control port does not reorder
        #     the parameters a caller already passes.
        if d_others:
            d_decls = ""
            d_fmt = ["O", "O"]  # x, out — both required, both first
            d_inserted = False
            d_addrs, d_narrow = "", ""
            for s in d_others:
                # gh-2144: at the row's width, narrowed after the parse.
                dd, df, da, dc, _ = _method_arg(
                    s, args_where, "return NULL;", enums
                )
                d_decls += f"{dd}\n"
                if s.get("default") is not None and not d_inserted:
                    d_fmt.append("|")
                    d_inserted = True
                d_fmt.append(df)
                d_addrs += f", {da}"
                d_narrow += f"\n{dc}" if dc else ""
            d_fmt_s = "".join(d_fmt)
            d_kwlist = ", ".join(
                f'"{n}"' for n in [xn, on] + [s["name"] for s in d_others]
            )
            d_sig = (
                f"{tname}_{name}({obj} *self, PyObject *args, PyObject *kwds)"
            )
            d_parse = (
                f"    static char *kwlist[] = {{{d_kwlist}, NULL}};\n"
                f"    PyObject *{xn}_obj, *{on}_obj;\n"
                f"{d_decls}"
                f"    if (!PyArg_ParseTupleAndKeywords(args, kwds,"
                f' "{d_fmt_s}", kwlist,\n'
                f"            &{xn}_obj, &{on}_obj{d_addrs}))\n"
                f"        return NULL;{d_narrow}"
            )
        else:
            d_sig = f"{tname}_{name}({obj} *self, PyObject *args)"
            d_parse = (
                f"    PyObject *{xn}_obj, *{on}_obj;\n"
                f'    if (!PyArg_ParseTuple(args, "OO", &{xn}_obj,'
                f" &{on}_obj)) return NULL;"
            )
        _out_guard = _coerce.out_buffer_guard(
            f"{on}_obj", out_npy, label=on, decrefs=f"Py_DECREF({xn}_arr);"
        )
        # gh-1716: the slice below clamps, so nothing is READ past the
        # caller's buffer -- but a count past `max_out` means the kernel
        # wrote past it, and a quietly trimmed view would hide that.
        _n_out_guard = _coerce.returned_count_c(
            "n_out", "max_out", f"{tname}.{name}", f"Py_DECREF({on}_arr);"
        )
        return f"""static PyObject *
{d_sig}
{{
{d_parse}
{closed_guard}
    PyArrayObject *{xn}_arr =
        {_coerce.array_arg(f"{xn}_obj", in_npy, "NPY_ARRAY_C_CONTIGUOUS", xn, _coerce.str_hint(a))};
    if (!{xn}_arr) return NULL;

{_out_guard}    PyArrayObject *{on}_arr =
        {_coerce.array_arg(f"{on}_obj", out_npy, "NPY_ARRAY_C_CONTIGUOUS | NPY_ARRAY_WRITEABLE", on)};
    if (!{on}_arr) {{ Py_DECREF({xn}_arr); return NULL; }}
{_again(f"Py_DECREF({xn}_arr); Py_DECREF({on}_arr);")}
    size_t n_in    = (size_t)PyArray_SIZE({xn}_arr);
    size_t max_out = (size_t)PyArray_SIZE({on}_arr);
    const {in_elem} *in_data = (const {in_elem} *)PyArray_DATA({xn}_arr);
    {out_elem} *out_data = ({out_elem} *)PyArray_DATA({on}_arr);
    size_t n_out;
{gil_open}    n_out = {fn}(self->h, in_data, n_in{d_scal_call}, out_data, max_out);
{gil_close(f"Py_DECREF({xn}_arr); Py_DECREF({on}_arr);")}    Py_DECREF({xn}_arr);
{_n_out_guard}
    /* Return {on}_arr[:n_out] — zero-copy view into the caller's buffer. */
    PyObject *stop  = PyLong_FromSsize_t((Py_ssize_t)n_out);
    PyObject *slice = stop ? PySlice_New(NULL, stop, NULL) : NULL;
    Py_XDECREF(stop);
    PyObject *view  = slice ? PyObject_GetItem((PyObject *){on}_arr, slice)
                            : NULL;
    Py_XDECREF(slice);
    Py_DECREF({on}_arr);
    return view;
}}
"""

    # (b) array-in (+ optional trailing scalars) → scalar / None return.
    # The array marshals like the capsule path; any further scalar args parse
    # after it and pass through to fn(self->h, in_data, n_in, <scalars>) — e.g.
    # ZmqSink.send(iq, fs, fc) -> wfm_zmq_sink_send(h, iq, n, fs, fc) (#308).
    if array_in:
        # gh-2207: the array, then the scalars in declared order -- `py_args`,
        # the order the stub's signature reads too.
        a, *others = py_args(m)
        in_elem, in_npy = _array_elem_npy(a["type"])
        if any(str(s.get("type", "")).endswith("[]") for s in others):
            raise NotImplementedError(
                f"handle method '{name}': more than one array arg is "
                "unsupported"
            )
        scal_call = "".join(f", {_create_call_arg(s)}" for s in others)
        b_call = f"{fn}(self->h, in_data, n_in{scal_call})"
        if raises_instead_of_returning(m):
            # gh-2186: `status_return` says this int is a status, not the
            # count jm reads it as by default -- the same raise as (a).
            b_ret = _status_call_c(
                m, b_call, gil_open, gil_close, "    Py_DECREF(x_arr);\n"
            )
        else:
            ret_to_py = (
                _to_py(returns, "r", returns_where)
                if returns
                else "(Py_INCREF(Py_None), Py_None)"
            )
            ret_decl = f"    {returns} r;\n" if returns else ""
            assign = "r = " if returns else ""
            b_ret = f"""{ret_decl}{gil_open}    {assign}{b_call};
{gil_close("Py_DECREF(x_arr);")}    Py_DECREF(x_arr);
    return {ret_to_py};"""
        body_tail = f"""{closed_guard}
    PyArrayObject *x_arr =
        {_coerce.array_arg("x_obj", in_npy, "NPY_ARRAY_C_CONTIGUOUS", a["name"], _coerce.str_hint(a))};
    if (!x_arr) return NULL;
{_again("Py_DECREF(x_arr);")}    size_t n_in = (size_t)PyArray_SIZE(x_arr);
    const {in_elem} *in_data = (const {in_elem} *)PyArray_DATA(x_arr);
{b_ret}"""
        # Trailing scalars parse with keywords + defaults (gh-178 review #6: the
        # hand-written send(iq, fs, fc=…) had an fc default the old positional
        # PyArg_ParseTuple dropped); a `default` inserts the `|` optional split,
        # same as shape (a). With no trailing scalars it stays positional `O`.
        if others:
            scal_decls = ""
            fmt_parts = ["O"]
            inserted = False
            scal_addrs, scal_narrow = "", ""
            for s in others:
                # gh-2144: at the row's width, narrowed after the parse.
                sd, sf, sa, sc, _ = _method_arg(
                    s, args_where, "return NULL;", enums
                )
                scal_decls += f"{sd}\n"
                if s.get("default") is not None and not inserted:
                    fmt_parts.append("|")
                    inserted = True
                fmt_parts.append(sf)
                scal_addrs += f", {sa}"
                scal_narrow += f"{sc}\n" if sc else ""
            fmt_b = "".join(fmt_parts)
            kwnames = [s["name"] for s in (a, *others)]
            kwlist_b = ", ".join(f'"{n}"' for n in kwnames)
            return f"""static PyObject *
{tname}_{name}({obj} *self, PyObject *args, PyObject *kwds)
{{
    static char *kwlist[] = {{{kwlist_b}, NULL}};
    PyObject *x_obj;
{scal_decls}    if (!PyArg_ParseTupleAndKeywords(args, kwds, "{fmt_b}", kwlist,
            &x_obj{scal_addrs}))
        return NULL;
{scal_narrow}{body_tail}
}}
"""
        return f"""static PyObject *
{tname}_{name}({obj} *self, PyObject *args)
{{
    PyObject *x_obj;
    if (!PyArg_ParseTuple(args, "O", &x_obj)) return NULL;
{body_tail}
}}
"""

    # (a) scalar / path args → scalar / None / status-raise. With args, support
    # keyword passing + defaults (#319) via PyArg_ParseTupleAndKeywords (mirrors
    # tp_init and module functions); a no-arg method stays a plain METH_VARARGS
    # stub. A `path` arg (gh-565) crosses as a borrowed `const char *` via the
    # ctor's `_arg_*` coercion, released after the call (gh-219). An `error =
    # "<category>"` (gh-565) or a `status_return = true` (gh-2186) marks an
    # `int`-returning method a status check: the method returns None and
    # raises on a non-zero rc, as the object side's `status_return` (gh-432)
    # and `wfm_writer.destroy`'s fallible close (gh-541) do.
    call = ", ".join(["self->h"] + [_create_call_arg(a) for a in margs])
    # path borrows are released only AFTER the C call has copied them (gh-219).
    fs_release = "".join(
        f"    {_coerce.path_release(a['name'])}\n"
        for a in margs
        if a.get("type") == "path"
    )
    if raises_instead_of_returning(m):
        ret = _status_call_c(
            m, f"{fn}({call})", gil_open, gil_close, fs_release
        )
    elif returns:
        ret = f"""    {returns} r;
{gil_open}    r = {fn}({call});
{gil_close(" ".join(fs_release.split()))}{fs_release}    return {_to_py(returns, "r", returns_where)};"""
    else:
        ret = f"""{gil_open}    {fn}({call});
{gil_close(" ".join(fs_release.split()))}{fs_release}    Py_RETURN_NONE;"""

    if margs:
        decls = ""
        fmt_parts = []
        addrs_list = []
        narrow = ""
        inserted = False
        for a in margs:
            # gh-565: a path is the ctor's fspath coercion (O& +
            # FSConverter), a required positional -- no `default`, so it
            # never trips the `|`. gh-2144: a scalar parses at its row's
            # width and is narrowed after the parse, releasing any path
            # borrow on a refusal; an enum choice is validated there
            # (gh-2228), releasing the same.
            d, f, ad, conv = (
                (_arg_decl(a), _arg_fmt(a), _arg_addr(a), "")
                if a.get("type") == "path"
                else _method_arg(
                    a, args_where, _parse_fail(margs, "return NULL;"), enums
                )[:4]
            )
            decls += f"{d}\n"
            if a.get("default") is not None and not inserted:
                fmt_parts.append("|")  # everything after is optional
                inserted = True
            fmt_parts.append(f)
            addrs_list.append(ad)
            narrow += f"{conv}\n" if conv else ""
        fmt = "".join(fmt_parts)
        kwlist = ", ".join(f'"{a["name"]}"' for a in margs)
        addrs = ", ".join(addrs_list)
        # gh-219: release any path borrow if PyArg fails after its converter ran.
        fs_fail = "".join(
            f"        {_coerce.path_release(a['name'])}\n"
            for a in margs
            if a.get("type") == "path"
        )
        parse_fail = (
            f" {{\n{fs_fail}        return NULL;\n    }}"
            if fs_fail
            else " return NULL;"
        )
        return f"""static PyObject *
{tname}_{name}({obj} *self, PyObject *args, PyObject *kwds)
{{
    static char *kwlist[] = {{{kwlist}, NULL}};
{decls}    if (!PyArg_ParseTupleAndKeywords(args, kwds, "{fmt}", kwlist,
            {addrs})){parse_fail}
{narrow}{closed_guard}
{ret}
}}
"""

    return f"""static PyObject *
{tname}_{name}({obj} *self, PyObject *args)
{{
    (void)args;
{closed_guard}
{ret}
}}
"""


# ── module-level factories (alternate constructors — gh-565) ──────────────────


def _emit_factory(cfg: dict, module: str, f: dict) -> str:
    """Emit one module-level factory function — an alternate constructor.

    ``PlanFromBlob(blob) -> Plan``: parse the factory's ``init_params`` (a
    ``bytes`` blob / ``path`` / scalars, via the same ``_arg_*`` coercion the
    ctor uses), call ``create_fn`` to build a FRESH handle, wrap it in a
    tp_alloc'd instance of the module's type (bypassing ``tp_init`` — a restore
    is not the primary ctor), and return it. The created object is named
    ``self`` so :func:`_cache_fetch` / the destroy helpers apply verbatim.

    A restore has no primary-ctor arguments, so the expr-stashed init scalars
    (:func:`_stash_inits`) stay zero — a documented limitation, since the blob
    reconstructs the handle wholesale and those Python-side values are simply
    unavailable. ``cache = true`` getters ARE resolved (they read the rebuilt
    handle, not the stashed inits)."""
    tname = C.handle_type_name(cfg, module)
    obj = f"{tname}Object"
    htype = C.handle_type(cfg, module)
    mp = C.module_paths(module)
    fname = f["name"]
    create_fn = f["create_fn"]
    ips = list(f.get("init_params", []))

    # gh-2144: each scalar at its row's width, narrowed after the parse.
    parts = [
        _arg_parse(
            a,
            f"handle module '{module}' factory '{fname}' init_params",
            _parse_fail(ips, "return NULL;"),
            _capsule.CTOR_ARRAY_HOME,
        )
        for a in ips
    ]
    decls = "\n".join(d for d, _f, _a, _c in parts)
    fmt = "".join(f for _d, f, _a, _c in parts)
    addrs = ", ".join(ad for _d, _f, ad, _c in parts)
    narrow = "".join(f"{c}\n" for _d, _f, _a, c in parts if c)
    # gh-2228: an enum param parsed its choice string and the call passed
    # `_arg_<name>`, which nothing declared. Validated as `tp_init` does.
    narrow += "".join(
        _enumc.validate_c(
            a["name"],
            a["enum"],
            C.enums(cfg),
            fail=_parse_fail(ips, "return NULL;"),
        )
        + "\n"
        for a in ips
        if a.get("enum")
    )
    call_args = ", ".join(_create_call_arg(a) for a in ips)
    parse = (
        f'    if (!PyArg_ParseTuple(args, "{fmt}", {addrs}))\n'
        f"        return NULL;\n{narrow}"
        if ips
        else "    (void)args;\n"
    )
    # path borrows are released only AFTER create_fn copies them (gh-219);
    # bytes (y#) borrows need no release (valid for the call's duration).
    fs_decref = "".join(
        f"    {_coerce.path_release(a['name'])}\n"
        for a in ips
        if a.get("type") == "path"
    )
    # Alloc-failure cleanup destroys the just-built handle directly (self is
    # not yet allocated, so the self->h teardown helpers do not apply here).
    close_fn = C.handle_close_fn(cfg, module)
    free_h = "free(_h); " if C.handle_init_fn(cfg, module) else ""
    destroy_h = (f"{close_fn}(_h); " if close_fn else "") + free_h
    cache = _cache_fetch(cfg, module)
    cache_block = f"{cache}\n" if cache else ""
    return f"""static PyObject *
{mp.leaf}_{fname}(PyObject *_mod, PyObject *args)
{{
    (void)_mod;
{decls}
{parse}    {htype} *_h = {create_fn}({call_args});
{fs_decref}    if (!_h) {{
{_diagnostics.pending_error_c("return NULL;")}        PyErr_SetString(PyExc_ValueError, "{fname} failed");
        return NULL;
    }}
    {obj} *self = ({obj} *){tname}Type.tp_alloc(&{tname}Type, 0);
    if (!self) {{
        {destroy_h}return NULL;
    }}
    self->h = _h;
    self->closed = 0;
{cache_block}    return (PyObject *)self;
}}
"""


def _factory_doc_lines(cfg: dict, module: str, f: dict) -> list[str]:
    """A factory function's docstring, as the ``.pyi`` carries it (indent 4).

    gh-1499: the factory's ``doc`` and its ``init_params``' ``doc`` were
    accepted by `_keys` and read by nothing -- both faces said ``"Construct a
    <T> via <create_fn>."`` whatever the author wrote. The two shapes are a
    module function's (`_stubs._fn_stub`): a documented parameter needs a
    ``Parameters`` section to live in, so it takes the numpy render; a
    ``doc`` alone renders as written; neither keeps the historical line, so a
    factory that declares no doc does not change. `render_ext` derives the
    ``ml_doc`` from these same lines.
    """
    from ._docstring import render_numpy_doc

    tname = C.handle_type_name(cfg, module)
    default = f"Construct a {tname} via {f['create_fn']}."
    ips = list(f.get("init_params", []))
    pdocs = {a["name"]: str(a["doc"]) for a in ips if a.get("doc")}
    if pdocs:
        return render_numpy_doc(
            None,
            f["name"],
            [(a["name"], _pyi_arg_ann(a, C.enums(cfg))) for a in ips],
            tname,
            override=default,
            authored_doc=str(f.get("doc") or ""),
            param_docs=pdocs,
            indent=4,
        )
    return authored_docstring(
        authored_doc_lines(str(f.get("doc") or "")) or [default], 4
    )


def render_factories(cfg: dict, module: str) -> str:
    """All factory functions for *module* (empty when none are declared)."""
    return "\n".join(
        _emit_factory(cfg, module, f) for f in C.handle_factories(cfg, module)
    )


# ── getsets (decoded-getter property — THE genuinely-new C) ───────────────────


def _scalar_out(g: dict) -> bool:
    """True if a getter's ``out`` is a scalar C type (return-by-value) rather
    than a struct filled through an out-pointer. A scalar getter ``T fn(h)``
    (e.g. ``double ddcr_get_norm_freq(s)``) backs a single writable property;
    a struct getter ``void fn(h, T *out)`` backs N decoded fields (#311).
    ``.get`` not ``[]`` so a per-field-getter table (no ``out``) is safe (#314)."""
    return g.get("out", "") in T._CTYPE_META


def _decode_field(f: dict, scalar: bool, where: str) -> str:
    """Decode one field's value (held in the C local ``tmp``) into a PyObject.

    The access expression is ``tmp`` for a scalar value (a scalar struct-getter
    ``out``, or a per-field ``getter``) or ``tmp.<from|name>`` for a struct
    getter's named member. The transform menu then applies:
      plain   → ``_to_py(<acc>)`` (reuses _CTYPE_META);
      enum    → ``PyUnicode_FromString(_enum_<e>[<acc>])`` (composer SSOT);
      scale   → ``_to_py(<acc> * <scale>)``;
      expr    → the verbatim-C ``expr`` (may reference ``tmp`` / ``tmp.<f>`` +
                stashed ``self-><init>``).

    *where* names the field's row in the refusal of a type that is not a
    scalar jm converts (gh-2009)."""
    acc = "tmp" if scalar else f"tmp.{f.get('from', f['name'])}"
    if f.get("expr"):
        return _to_py(f["type"], f["expr"], where)
    if f.get("enum"):
        table = _enumc.symbols("", f["enum"])[1]
        return f"PyUnicode_FromString({table}[{acc}])"
    if "scale" in f:
        return _to_py(f["type"], f"{acc} * {f['scale']}", where)
    return _to_py(f["type"], acc, where)


def _decode_field_stmts(f: dict, scalar: bool, enums: dict, where: str) -> str:
    """Statements ending in a ``return`` that decode one field (gh-521).

    Every non-enum transform is the historical one-line
    ``return <expr>;`` — byte-identical to what :func:`_decode_field` produced
    inline before this split.

    An ``enum`` field is range-checked first. A handle module wraps an
    external resource, so its enum-valued fields are typically decoded from
    data the process does not control — gh-514's motivating case was a Midas
    BLUE header's format mode designator, where unsupported modes provably
    occur in real files. Indexing the SSOT table blind therefore read past its
    end on any code outside the table: at exactly ``n_choices`` that is the
    NULL terminator (``PyUnicode_FromString(NULL)``), and beyond it arbitrary
    memory. In a built extension this **segfaulted** the interpreter rather
    than raising. The check turns an unsupported code into a ValueError the
    caller can act on, which is the same distinction gh-514 was about.

    *enums* is the ``[[enum]]`` registry. An enum it cannot resolve keeps
    the unchecked form rather than emitting a check that rejects everything.
    *where* names the field's row for :func:`_decode_field`.
    """
    if not _decoded_enum(f) or not enums.get(f["enum"]):
        return f"    return {_decode_field(f, scalar, where)};"
    acc = "tmp" if scalar else f"tmp.{f.get('from', f['name'])}"
    # gh-1450: one emitter for int -> choice string, shared by every face,
    # so an enum bound to C constants is searched rather than indexed here
    # as everywhere else.
    return _enumc.decode_c(f["name"], f["enum"], acc, enums)


def _field_doc(cfg: dict, module: str, g: dict, f: dict) -> str:
    """The manifest ``doc`` a decoded-getter property renders, or ``""``.

    gh-1499. A field's own ``doc`` documents its property. A getter-level
    ``doc`` documents the property only when the getter has exactly one field
    -- the rule the header ``@brief`` already follows here (gh-374), and for
    the same reason: a struct getter backing N properties has no one member
    its text belongs to. Declared there it is REFUSED rather than dropped;
    both keys were accepted by `_keys` and read by nothing, and silently
    picking one field, or copying the text onto all of them, would each
    document something the author did not write.
    """
    fields = g.get("fields", [])
    if g.get("doc") and len(fields) != 1:
        raise ValueError(
            f"handle '{C.handle_type_name(cfg, module)}': the getter "
            f"'{g.get('fn') or '(per-field)'}' has a `doc` but backs "
            f"{len(fields)} properties, so it documents none of them -- "
            f"move the text to each field's own `doc`."
        )
    own = f.get("doc") or (g.get("doc") if len(fields) == 1 else "")
    return str(own or "")


def _field_summary(
    g_block: "DoxyBlock | None", f: dict, enum_reg: dict[str, list[str]]
) -> str:
    """The summary line of a decoded-getter property's docstring.

    A single-field getter's ``@brief`` (*g_block*, ``None`` otherwise),
    unless the field decodes an enum, whose choices only the manifest
    knows; else the synthesized `_pyi_prop_doc` line (gh-374).
    """
    enum_name: str | None = f.get("enum")
    if g_block is not None and g_block.brief and not enum_name:
        return g_block.brief
    ann = "str" if enum_name else _pyi_scalar(f["type"])
    return _pyi_prop_doc(f["name"], ann, enum_name, enum_reg)


def _field_setter_doc(
    cfg: dict,
    module: str,
    g: dict,
    f: dict,
    doc_blocks: "dict[str, str] | None",
    *,
    runtime: bool,
) -> list[str]:
    """A refusing ``writable_fn`` field's docstring, on either face (gh-2214).

    ``[]`` unless the field declares ``error``, so every other field keeps
    the one-line docstring it had. With it, the property documents what an
    assignment raises, from `_diagnostics.property_raises_doc` -- the pair
    `render_getsets` raises with -- through the renderers an object
    property's ``Raises`` goes through, so the runtime text is the stub's
    without its indent.
    """
    set_fn = f.get("writable_fn") or ""
    raises = _diagnostics.property_raises_doc(f, set_fn) if set_fn else []
    if not raises:
        return []
    from ._docstring import render_numpy_doc, render_runtime_doc

    fields = g.get("fields", [])
    g_block = (
        _method_block(doc_blocks or {}, g.get("fn"), None)
        if len(fields) == 1
        else None
    )
    summary = _field_summary(g_block, f, C.enums(cfg))
    authored = _field_doc(cfg, module, g, f)
    if runtime:
        return render_runtime_doc(
            None, f["name"], [], "None", summary,
            authored_doc=authored, raises=raises,
        )  # fmt: skip
    return render_numpy_doc(
        None, f["name"], [], "None", summary,
        indent=8, authored_doc=authored, raises=raises,
    )  # fmt: skip


def render_getsets(
    cfg: dict, module: str, doc_blocks: "dict[str, str] | None" = None
) -> tuple[str, str]:
    """Emit the decoded-getter getter functions + the getset table.

    Returns ``(funcs, table_name)``. For each ``getters[]`` entry we call the
    shared C getter ``fn(self->h, &tmp)`` once per property access (or read a
    cached ``tmp`` resolved in ``tp_init`` when ``cache = true``), then decode
    each declared field. This getter→struct→named-fields decode is the new code;
    the getset *table* shape mirrors the composer's read-only getsets.

    A ``writable_fn`` field declaring ``error`` / ``error_message`` (gh-2214)
    tests the setter's ``int`` and raises on a non-zero one, the object
    property's contract (gh-2182); *doc_blocks* gives its runtime docstring
    the summary the ``.pyi`` beside it uses."""
    tname = C.handle_type_name(cfg, module)
    obj = f"{tname}Object"
    funcs: list[str] = []
    rows: list[str] = []
    # gh-521: the SSOT registry supplies each enum's length for the decode
    # range check below.
    _enum_reg = C.enums(cfg)

    closed_get = f"""    if (self->closed) {{
        PyErr_SetString(PyExc_RuntimeError, "{tname} is closed");
        return NULL;
    }}"""

    for gi, g in enumerate(C.handle_getters(cfg, module)):
        # A table with a shared `fn` fills one `tmp` per access (struct), or
        # returns it by value (scalar out), or reads the cached tmp (cache=true).
        # A table whose fields each name their own `getter` has no shared fetch
        # (#314); each field call sites its own scalar getter below.
        table_fetch = ""
        scalar = False
        if g.get("fn"):
            out_t = g["out"]
            scalar = _scalar_out(g)
            if truthy(g.get("cache")):
                table_fetch = f"    {out_t} tmp = self->_g{gi};"
            elif scalar:
                table_fetch = f"""    {out_t} tmp;
{closed_get}
    tmp = {g["fn"]}(self->h);"""
            else:
                table_fetch = f"""    {out_t} tmp;
{closed_get}
    {g["fn"]}(self->h, &tmp);"""
        for f in g.get("fields", []):
            n = f["name"]
            # gh-2009: how a refusal names this field's row. A getter row
            # whose fields each name their own `getter` has no `fn`.
            g_fn = f" '{g['fn']}'" if g.get("fn") else ""
            f_where = f"handle module '{module}' getter{g_fn} fields row '{n}'"
            field_getter = f.get("getter")
            if field_getter:
                # #314: a field with its own scalar getter `T fn(h)` — fetch
                # per field (live, return-by-value), decode `tmp` as a scalar.
                # `tmp` is typed by the GETTER's return type (`returns`), not the
                # field's decoded type — so a derived `expr` whose result type
                # differs from the accessor's return (a bool `clipped` over a
                # double peak) keeps full precision and the right C type (gh-326).
                #
                # gh-333: when the field has an `expr`, the getter's return type
                # is (almost always) NOT the decoded `type` — defaulting `tmp` to
                # `type` would truncate the getter's value BEFORE the expr runs,
                # silently (it compiles since gh-330 added <stdbool.h>). Require
                # `returns` for an expr field rather than guess.
                if f.get("expr") and "returns" not in f:
                    raise ValueError(
                        f"handle '{C.handle_type_name(cfg, module)}': "
                        f"per-field getter '{f['name']}' has an `expr` but no "
                        f"`returns` — declare the C return type of getter "
                        f"'{field_getter}' (the expr operates on `tmp` of that "
                        f"type, then decodes to '{f['type']}'). Without it the "
                        f"getter value is silently truncated to '{f['type']}' "
                        f"before the expr."
                    )
                gtype = f.get("returns", f["type"])
                fetch = f"""    {gtype} tmp;
{closed_get}
    tmp = {field_getter}(self->h);"""
                f_scalar = True
            else:
                fetch = table_fetch
                f_scalar = scalar
            # gh-521: the enum decode is range-checked, so the body is built
            # as statements rather than a single return expression.
            funcs.append(f"""static PyObject *
{tname}_get_{n}({obj} *self, void *closure)
{{
    (void)closure;
{fetch}
{_decode_field_stmts(f, f_scalar, _enum_reg, f_where)}
}}
""")
            # A field naming a `writable_fn` also emits a (setter) slot calling
            # set_fn(self->h, v) with v coerced from the PyObject (#311).
            set_fn = f.get("writable_fn")
            # gh-2214: `error` needs the setter call it tests.
            validate_setter_error(
                f_where,
                f,
                no_setter=""
                if set_fn
                else "this field names no writable_fn, so it has no setter."
                " Add writable_fn, or drop error.",
            )
            # gh-1499: the property's `doc`, the text `render_pyi` puts on the
            # same member. NULL (as before) when none is declared.
            _doc_c = authored_c_doc(_field_doc(cfg, module, g, f))
            _refusing = _field_setter_doc(
                cfg, module, g, f, doc_blocks, runtime=True
            )
            if _refusing:
                _doc_c = _build_ml_doc(_refusing)
            if set_fn:
                # gh-2144: the setter faces' one conversion -- at the row's
                # width, range-checked. It parsed straight into the type.
                parse = scalar_parse_c(
                    f["type"],
                    "value",
                    "v",
                    "return -1;",
                    label=n,
                    meta=_capsule.scalar_meta(f["type"], f_where),
                )
                # gh-2214: with `error`, the setter's int is tested.
                set_call = _diagnostics.setter_call_c(
                    f"{set_fn}(self->h, v)",
                    _diagnostics.property_declared_raise(f, set_fn),
                )
                funcs.append(f"""static int
{tname}_set_{n}({obj} *self, PyObject *value, void *closure)
{{
    (void)closure;
    if (self->closed) {{
        PyErr_SetString(PyExc_RuntimeError, "{tname} is closed");
        return -1;
    }}
    if (value == NULL) {{
        PyErr_SetString(PyExc_AttributeError,
            "cannot delete '{n}'");
        return -1;
    }}
{parse}{_inflight.recheck("self", "k(self->h)", "", f"{tname} is closed", fail="-1")}{set_call}    return 0;
}}
""")
                rows.append(
                    f'    {{"{n}", (getter){tname}_get_{n}, '
                    f"(setter){tname}_set_{n}, {_doc_c}, NULL}},"
                )
            else:
                rows.append(
                    f'    {{"{n}", (getter){tname}_get_{n}, '
                    f"NULL, {_doc_c}, NULL}},"
                )

    # gh-794: `_capsule` — the handle lending its opaque pointer, borrowed.
    # Emitted last so it never disturbs the getter numbering above, and only
    # when declared, so every existing handle module renders byte-identically.
    _cap = C.published_capsule(cfg, module)
    if _cap:
        funcs.append(
            f"static PyObject *\n"
            f"{tname}_get__capsule({obj} *self,"
            f" void *Py_UNUSED(closure))\n"
            f"{{\n"
            # The closed guard is not optional here: handing out a capsule
            # over a closed handle is exactly the use-after-free the RAII
            # protocol exists to prevent, and the consumer has no way to
            # notice. Same reasoning as gh-788 gap 4's destroyed guard.
            f"{closed_get}\n"
            + _capsule_new_c("self->h", _cap, tname, lent_flag="self->lent")
            + "\n}"
        )
        rows.append(
            f'    {{"_capsule", (getter){tname}_get__capsule, NULL,\n'
            f'     "Borrowed {_cap} capsule for this handle.\\n\\n"\n'
            f'     "It never frees the handle, and keeps this object alive;\\n"\n'
            f'     "it is valid until the handle is closed.",\n'
            f"     NULL}},"
        )

    table_name = f"{tname}_getset"
    table = (
        f"static PyGetSetDef {table_name}[] = {{\n"
        + "\n".join(rows)
        + ("\n" if rows else "")
        + "    {NULL, NULL, NULL, NULL, NULL}\n};\n"
    )
    return "\n".join(funcs) + "\n" + table, table_name


def _cache_fetch(cfg: dict, module: str) -> str:
    """The ``tp_init`` body resolving every ``cache = true`` getter into the
    object's stashed struct (fixed metadata read once)."""
    out = []
    for gi, g in enumerate(C.handle_getters(cfg, module)):
        if truthy(g.get("cache")):
            if _scalar_out(g):
                out.append(f"    self->_g{gi} = {g['fn']}(self->h);")
            else:
                out.append(f"    {g['fn']}(self->h, &self->_g{gi});")
    return "\n".join(out)


# ── the whole type (struct + dealloc + close + context-manager) ───────────────


def render_type(
    cfg: dict, module: str, doc_blocks: "dict[str, str] | None" = None
) -> str:
    """Emit the handle ``PyTypeObject`` — struct, tp_init, methods, decoded
    getsets, and the RAII protocol (idempotent ``close`` + context-manager +
    ``tp_dealloc``). The close / enter / exit / dealloc shape is reused verbatim
    from the composer."""
    tname = C.handle_type_name(cfg, module)
    obj = f"{tname}Object"
    type_obj = f"{tname}Type"
    htype = C.handle_type(cfg, module)
    close_fn = C.handle_close_fn(cfg, module)
    pkg = C.project_name(cfg)
    pkg_path = C.handle_package_resolved(cfg, module)
    dotted = f"{pkg}.{pkg_path.replace('/', '.')}.{tname}"

    # struct: opaque handle + closed flag + stashed init scalars (expr refs) +
    # one cached out-struct per cache=true getter.
    stash_fields = "".join(
        f"    {ct} {n};\n" for n, ct in _stash_inits(cfg, module)
    )
    cache_fields = "".join(
        f"    {g['out']} _g{gi};\n"
        for gi, g in enumerate(C.handle_getters(cfg, module))
        if truthy(g.get("cache"))
    )
    # gh-2272: the in-flight count, on a handle with a GIL-free method.
    releases = any(
        truthy(m.get("nogil")) for m in C.handle_methods(cfg, module)
    )
    inflight_field = _inflight.struct_field() if releases else ""
    # gh-2346: a handle that publishes a capsule records each lend, so that
    # close() can leave the teardown to dealloc (see `close` below).
    lends = bool(C.published_capsule(cfg, module))
    lent_field = (
        "    int       lent; /* gh-2346: the handle was lent */\n"
        if lends
        else ""
    )
    struct = f"""typedef struct {{
    PyObject_HEAD
    {htype} *h;
    int       closed;
{lent_field}{stash_fields}{cache_fields}{inflight_field}}} {obj};
"""

    # RAII — idempotent close + context-manager + dealloc (composer pattern).
    # For an init-in-place handle (gh-315) jm owns the malloc, so it free()s the
    # struct (after an optional close_fn that finalizes owned members); a
    # create_fn handle is released by close_fn alone.
    init_fn = C.handle_init_fn(cfg, module)
    destroy = _destroy_silent(cfg, module)

    # gh-178 review #5: when close_fn reports a status code (close_returns set),
    # close() captures it and raises RuntimeError on a non-zero result — the
    # hand-written close did (wfm_writer_close patches the BLUE data_size and can
    # fail on a short write). The handle is still torn down and marked closed
    # before raising (one-shot), so the error never double-closes. tp_dealloc
    # keeps the silent teardown — a destructor must not raise.
    close_ret = C.handle_close_returns(cfg, module)
    if close_ret:
        free_s = "        free(self->h);\n" if init_fn else ""
        close_body = f"""        {close_ret} _rc = {close_fn}(self->h);
{free_s}        self->h = NULL;
        self->closed = 1;
        if (_rc != 0) {{
            PyErr_Format(PyExc_RuntimeError,
                "{close_fn} failed (rc=%d)", (int)_rc);
            return NULL;
        }}"""
    else:
        close_body = f"""        {destroy}
        self->closed = 1;"""
    # gh-2346: once lent, close() only marks the handle closed (every method
    # refuses from then on) and dealloc runs the teardown. A consumer that
    # kept the pointer (`retain`) keeps this object alive, so dealloc cannot
    # run under it; tearing down here left that consumer reading freed
    # memory. A close_fn status is then not reported, as in dealloc.
    if lends:
        close_body = (
            "        if (self->lent) {\n"
            "            self->closed = 1;\n"
            "        } else {\n"
            + "\n".join(
                "    " + ln if ln else ln for ln in close_body.split("\n")
            )
            + "\n        }"
        )

    # gh-2272: a method that released the GIL may still be running on
    # self->h. Refuse new calls first (every method checks `closed`), then
    # wait for it; the free below reads a handle nothing is using.
    wait_s = (
        "        self->closed = 1;\n"
        + _inflight.wait("self", "self->closed = 0; return NULL;")
        if releases
        else ""
    )
    close = f"""static PyObject *
{tname}_close({obj} *self, PyObject *Py_UNUSED(ignored))
{{
    if (!self->closed && self->h) {{
{wait_s}{close_body}
    }}
    Py_RETURN_NONE;
}}
"""
    ctx = ""
    ctx_rows = ""
    if C.handle_context(cfg, module):
        ctx = f"""static PyObject *
{tname}_enter({obj} *self, PyObject *Py_UNUSED(ignored))
{{
    Py_INCREF(self);
    return (PyObject *)self;
}}

static PyObject *
{tname}_exit({obj} *self, PyObject *args)
{{
    (void)args;
    return {tname}_close(self, NULL);
}}
"""
        ctx_rows = _gluedoc.context_rows(tname, tname)

    dealloc = f"""static void
{tname}_dealloc({obj} *self)
{{
    if ({"self->h && (!self->closed || self->lent)" if lends else "!self->closed && self->h"}) {{
        {destroy}
    }}
{_inflight.free("self") if releases else ""}    Py_TYPE(self)->tp_free((PyObject *)self);
}}
"""

    methods = "\n".join(
        _emit_method(cfg, module, m) for m in C.handle_methods(cfg, module)
    )
    getsets, getset_name = render_getsets(cfg, module, doc_blocks)

    # gh-1113: every author-declared method used to register with a NULL
    # `ml_doc`, so `help(Sink.drain)` was empty on EVERY handle module while
    # the `.pyi` beside it carried the vendored header's full numpy prose --
    # derived in the same render pass, from the same block. `close` (jm's own
    # plumbing) was the only member with a docstring.
    #
    # The text comes from `render_runtime_doc`, which shares `_numpy_sections`
    # with the stub face, so the two cannot say different things; the shape it
    # documents comes from `py_face`, the one chain the `.pyi` also reads.
    from ._docstring import render_runtime_doc

    _blocks = doc_blocks or {}
    method_rows = []
    for m in C.handle_methods(cfg, module):
        flags = method_flags(m)
        _face = py_face(m, C.enums(cfg))
        _block = _method_block(_blocks, m.get("fn"), m["name"])
        _override = str(m.get("doc", ""))
        _raises = _diagnostics.raises_doc(m, handle=True)
        # The SAME condition `render_pyi` uses, deliberately. With nothing
        # derivable `render_runtime_doc` still returns a skeleton -- summary,
        # `Parameters` with `Input.`, `Returns` with `Output.` -- while the
        # stub collapses to its one-line signature. Emitting the skeleton here
        # would make the two faces say different things for exactly the
        # methods that have nothing to say, which is the drift this whole
        # feature exists to close.
        if _block is not None or _override or _raises:
            # gh-1499: `doc` is the author's text, laid out as written --
            # `override` alone is wrapped as if it were a header `@brief`.
            _lines = render_runtime_doc(
                _block,
                m["name"],
                _face.py_params,
                _face.ann,
                override=_override,
                authored_doc=_override,
                raises=_raises,
            )
        else:
            _lines = [f"{_face.doc_call} -> {_face.ann}"]
        _ml = _build_ml_doc(_lines)
        # A METH_KEYWORDS function is a PyCFunctionWithKeywords: a direct
        # `(PyCFunction)` cast is -Wcast-function-type (gh-1856).
        _cast = (
            "(PyCFunction)(void (*)(void))"
            if "METH_KEYWORDS" in flags
            else "(PyCFunction)"
        )
        method_rows.append(
            f'    {{"{m["name"]}", {_cast}{tname}_{m["name"]}, '
            f"{flags},\n     {_ml}}},"
        )
    method_rows.append(
        f'    {{"close", (PyCFunction){tname}_close, METH_NOARGS, '
        f'"{close_doc(cfg, module)}"}},'
    )

    # ── serializable: state-blob triplet over the backing handle (gh-403) ─────
    # Mirrors the object binding (_context/_methods.py), but over self->h with
    # the closed guard and the module's `backing` C prefix.  The backing core
    # must provide the hand-written triplet (size_t <b>_state_bytes(const T*);
    # void <b>_get_state(const T*, void*); int <b>_set_state(T*, const void*)).
    state_methods = ""
    if C.is_serializable(cfg, module):
        backing = C.handle_backing(cfg, module)
        # gh-2470: the object face's emitter, and its rows.
        set_state_check = set_state_check_c(
            f"{backing}_set_state(self->h, PyBytes_AS_STRING(arg))",
            C.set_state_status_errors(cfg, module),
        )
        set_state_size = set_state_size_c(f"{backing}_state_bytes(self->h)")
        guard = (
            f"    if (self->closed) {{\n"
            f"        PyErr_SetString(PyExc_RuntimeError,"
            f' "{tname} is closed");\n'
            f"        return NULL;\n"
            f"    }}\n"
        )
        state_methods = f"""static PyObject *
{tname}_state_bytes({obj} *self, PyObject *Py_UNUSED(ignored))
{{
{guard}    return PyLong_FromSize_t({backing}_state_bytes(self->h));
}}

static PyObject *
{tname}_get_state({obj} *self, PyObject *Py_UNUSED(ignored))
{{
{guard}    size_t _n = {backing}_state_bytes(self->h);
    PyObject *_b = PyBytes_FromStringAndSize(NULL, (Py_ssize_t)_n);
    if (!_b)
        return NULL;
    {backing}_get_state(self->h, PyBytes_AS_STRING(_b));
    return _b;
}}

static PyObject *
{tname}_set_state({obj} *self, PyObject *arg)
{{
{guard}    if (!PyBytes_Check(arg)) {{
        PyErr_SetString(PyExc_TypeError, "set_state expects bytes");
        return NULL;
    }}
{set_state_size}{set_state_check}    Py_RETURN_NONE;
}}
"""
        method_rows.append(
            f'    {{"state_bytes", (PyCFunction){tname}_state_bytes,'
            ' METH_NOARGS, "Serialized state size in bytes."},'
        )
        method_rows.append(
            f'    {{"get_state", (PyCFunction){tname}_get_state, METH_NOARGS,'
            ' "Serialize the handle\'s mutable state to bytes."},'
        )
        _ss_rows = C.set_state_status_errors(cfg, module)
        method_rows.append(
            f'    {{"set_state", (PyCFunction){tname}_set_state,'
            f" {SET_STATE_FLAGS},"
            + (
                f"\n     {_build_ml_doc(set_state_doc(_ss_rows, runtime=True))}"
                if _ss_rows
                else f' "{SET_STATE_SUMMARY}"'
            )
            + "},"
        )
    method_table = "\n".join(method_rows)

    # gh-3186: `h` is NULL until a `tp_init` succeeds, and every method, getter
    # and setter tests only `closed`. So an instance starts closed, as a
    # composer's does (gh-2750), and `tp_init` or a factory opens it.
    new = f"""/* An instance whose __init__ has not succeeded is closed: every method and
   getter already refuses a closed handle, where a zeroed one passed a NULL
   to C. `tp_init` opens it. */
static PyObject *
{tname}_new(PyTypeObject *type, PyObject *args, PyObject *kwds)
{{
    (void)args;
    (void)kwds;
    {obj} *self = ({obj} *)type->tp_alloc(type, 0);
    if (!self)
        return NULL;
    self->closed = 1;
    return (PyObject *)self;
}}
"""

    return f"""{struct}
{new}
{render_tp_init(cfg, module)}
{methods}
{getsets}
{close}
{ctx}{dealloc}
{state_methods}static PyMethodDef {tname}_methods[] = {{
{method_table}
{ctx_rows}    {{NULL, NULL, 0, NULL}}
}};

static PyTypeObject {type_obj} = {{
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name      = "{dotted}",
    .tp_basicsize = sizeof({obj}),
    .tp_flags     = Py_TPFLAGS_DEFAULT,
    .tp_new       = {tname}_new,
    .tp_init      = (initproc){tname}_init,
    .tp_dealloc   = (destructor){tname}_dealloc,
    .tp_getset    = {getset_name},
    .tp_methods   = {tname}_methods,
    .tp_doc       = PyDoc_STR(
        {_class_doc_c(cfg, module, doc_blocks)}),
}};
"""


# ── whole-file assembly (mirrors _capsule.render_ext) ─────────────────────────


def render_ext(
    cfg: dict, module: str, doc_blocks: "dict[str, str] | None" = None
) -> str:
    """Render the full ``<module>_ext.c`` for a handle module (gh-306)."""
    backing = C.handle_backing(cfg, module)
    tname = C.handle_type_name(cfg, module)
    header = C.handle_header_resolved(cfg, module)
    mp = C.module_paths(module)
    leaf = mp.leaf
    opt_backend = C.handle_optional_backend(cfg, module)

    # The optional backend is declared a weak extern so its absence is a NULL
    # symbol at link time rather than an unresolved reference (the guard checks
    # it). GCC/Clang honour __attribute__((weak)) on a forward declaration.
    weak_decl = ""
    if opt_backend:
        weak_decl = (
            "/* Optional backend: weak so a platform without it links with the\n"
            " * symbol resolving to NULL; tp_init raises NotImplementedError. */\n"
            f"extern __typeof__({opt_backend}) {opt_backend} "
            "__attribute__((weak));\n"
        )

    # gh-1583: the include of a jm header is spelled by the layout.
    _common_h = INC.include("clib_common.h", cfg)
    parts = [
        f"""/*
 * {mp.cname}_ext.c — handle extension: typed `{tname}` over `{backing}` (jm; gh-306).
 *
 * `{tname}` wraps an opaque {C.handle_type(cfg, module)} *; the resource logic
 * lives hand-written in the backing _core.c. This file is pure generated glue —
 * lifecycle, arg coercion, numpy marshaling, decoded-getter properties, RAII.
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#define NPY_NO_DEPRECATED_API NPY_1_7_API_VERSION
#include <numpy/arrayobject.h>
#include "{_common_h}"
{_coerce.TU_INCLUDES_C}
#include <math.h>
#include <stdbool.h>
#include <stdlib.h>

#include "{header}"
{weak_decl}
{_coerce.TU_HELPERS_C}""",
        render_enum_tables(cfg, module),
        render_type(cfg, module, doc_blocks),
    ]

    # Module-level factories (alternate constructors, gh-565): their functions
    # plus a module PyMethodDef table wired into the moduledef. Absent factories
    # keep the historical NULL m_methods slot (zero churn).
    factories = C.handle_factories(cfg, module)
    if factories:
        parts.append(render_factories(cfg, module))
        from ._docstring import docstring_body

        # gh-1499: the stub's docstring, derived -- one text, both faces.
        _fn_entries = "".join(
            f'    {{"{f["name"]}", (PyCFunction){leaf}_{f["name"]},'
            f" {FACTORY_FLAGS},\n"
            f"     "
            f"{_build_ml_doc(docstring_body(_factory_doc_lines(cfg, module, f), 4))}"
            f"}},\n"
            for f in factories
        )
        parts.append(
            f"static PyMethodDef {leaf}_functions[] = {{\n"
            f"{_fn_entries}"
            f"    {{NULL, NULL, 0, NULL}}\n"
            f"}};\n"
        )
        _m_methods = f"{leaf}_functions"
    else:
        _m_methods = "NULL"

    parts.append(f"""static struct PyModuleDef _moduledef = {{
    PyModuleDef_HEAD_INIT, "{leaf}", {module_m_doc(cfg, module)}, -1, {_m_methods},
    NULL, NULL, NULL, NULL
}};

PyMODINIT_FUNC
PyInit_{leaf}(void)
{{
    import_array();
    if (PyType_Ready(&{tname}Type) < 0) return NULL;
    PyObject *m = PyModule_Create(&_moduledef);
    if (!m) return NULL;
    Py_INCREF(&{tname}Type);
    if (PyModule_AddObject(m, "{tname}", (PyObject *)&{tname}Type) < 0) {{
        Py_DECREF(&{tname}Type);
        Py_DECREF(m);
        return NULL;
    }}
{_procglobal.init_tail_c(cfg, module)}    return m;
}}
""")
    return "\n".join(parts)


# ── CMakeLists.txt (mirrors _capsule.render_cmake) ────────────────────────────


def render_cmake(cfg: dict, module: str) -> str:
    """Render the handle module's ``CMakeLists.txt`` — one Python-extension
    target linking the ``link = true`` dependency cores + ``extra_link_libs``,
    dropping the ``.so`` into the (optionally overridden) package directory.
    Mirrors the capsule CMake generator exactly."""
    mp = C.module_paths(module)
    cname = mp.cname
    out_pkg = C.handle_package_resolved(cfg, module)

    link_cores = C.dep_link_libs(C.handle_depends_on(cfg, module))
    extra = C.handle_extra_link_libs(cfg, module)
    link_lines = "".join(f"    {lib}\n" for lib in link_cores + extra)

    return R.with_extra_cmake(
        f"""if({_modplatforms.cmake_guard(cfg, module)})

# {cname} — handle extension: typed `{C.handle_type_name(cfg, module)}` over \
`{C.handle_backing(cfg, module)}` (gh-306).
# The resource logic lives in the backing _core.c; this is pure generated glue.
# Generated by just-makeit from [module.{module}] — edit the manifest, not this.
{_capsule.extension_cmake(module, link_lines, out_pkg, " " + INC.CMAKE_INC)}
endif()
""",
        cname,
    )


# ── .pyi type stub (mirrors _capsule.render_pyi, class-shaped) ────────────────


def _pyi_scalar(ctype: str) -> str:
    """Python annotation for a scalar C arg / field type."""
    return _capsule._pyi_scalar(ctype)


def _pyi_arg_ann(a: dict, enums: "dict[str, list[str]]") -> str:
    """Python annotation for a handle create_arg (path, string, enum, scalar).

    An enum arg's annotation is an :class:`~_docstring.EnumAnn`:
    ``Literal[...]`` of its choices (gh-2736), carrying them, so a method's
    ``Parameters`` section documents them (gh-2379). *enums* is required:
    every signature and every docstring asks with the registry, so the two
    cannot spell one argument differently."""
    if a.get("type") == "path":
        # gh-623: same PyUnicode_FSConverter coercion as every other path
        # surface (see _coerce), so the same annotation.
        return _coerce.PATH_PY_TYPE
    if a.get("type") == "string":
        return "str"
    if a.get("type") == "bytes":
        return "bytes"  # gh-565: opaque blob init-param
    if a.get("enum"):
        from ._docstring import EnumAnn

        return EnumAnn(enums.get(a["enum"]) or [])
    return _pyi_scalar(a.get("type", "int"))


def _method_block(
    doc_blocks: dict[str, str], fn: str | None, name: str | None
) -> DoxyBlock | None:
    """Parse the Doxygen block for C function *fn* out of *doc_blocks*.

    *doc_blocks* maps a C function name to its raw ``/** ... */`` comment (as
    produced by :func:`_docstring.extract_doc_blocks` over the vendored backing
    header). Returns a :class:`_docstring.DoxyBlock`, or ``None`` when there is
    no block or the block is only jm's trivial scaffold brief. *name* lets the
    parser suppress that trivial-brief case (gh-374)."""
    raw = doc_blocks.get(fn) if fn else None
    if not raw:
        return None
    from ._docstring import parse_doxygen_block

    return parse_doxygen_block(raw, name)


def _class_doc_lines(
    cfg: dict, module: str, doc_blocks: "dict[str, str] | None"
) -> list[str]:
    """The handle class's docstring, as the ``.pyi`` carries it.

    One call for both faces (gh-1499): `render_pyi` splices these lines into
    the class body and `_class_doc_c` derives ``tp_doc`` from them. ``tp_doc``
    was a fixed ``"<T> — handle over `<backing>`."`` sentence while the stub
    carried the summary and a ``Parameters`` block, so ``help(T)`` and the
    ``.pyi`` described two different classes and a ``create_args`` doc had no
    runtime face at all.
    """
    return _pyi_class_docstring(
        C.handle_type_name(cfg, module),
        C.handle_create_args(cfg, module),
        C.enums(cfg),
        _method_block(doc_blocks or {}, C.handle_create_fn(cfg, module), None),
        C.handle_close_fn(cfg, module),
    )


def _class_doc_c(
    cfg: dict, module: str, doc_blocks: "dict[str, str] | None"
) -> str:
    """``tp_doc`` for the handle type: the stub's class docstring, derived."""
    from ._docstring import CLASS_INDENT, docstring_body

    return _build_ml_doc(
        docstring_body(_class_doc_lines(cfg, module, doc_blocks), CLASS_INDENT)
    )


def _pyi_class_docstring(
    tname: str,
    create_args: list[dict[str, object]],
    enum_reg: dict[str, list[str]],
    create_block: DoxyBlock | None = None,
    close_fn: str = "",
) -> list[str]:
    """Indented lines (4-space) for the class-level numpy-style docstring.

    Emits a ``Parameters`` block from *create_args* with default values and
    enum choices surfaced — the content hidden by ``= ...`` in the signature.
    When *create_block* (the parsed Doxygen for the ``create_fn``) is present,
    its ``@brief`` becomes the class summary, its body paragraphs the extended
    description, and its ``@param`` descriptions annotate the matching
    constructor parameters — so the vendored backing header documents the class
    (gh-374). Its block tags fill ``Notes`` / ``Warnings`` / ``See Also`` as a
    method's do (gh-3080), less the constructor note jm scaffolds naming
    *close_fn*, the function that frees the object -- the Python object frees
    itself. Absent a block, the summary falls back to ``"<Type> handle."`` and
    the output is byte-identical to the pre-enrichment stub.

    gh-747: this was jm's **third** hand-written copy of the class-docstring
    layout, and the one gh-744 missed — it wrapped body paragraphs at a
    hard-coded 72 and emitted ``@param`` descriptions and enum choices at
    whatever length they came out (108 columns in doppler's ``wfm_sink.pyi``).
    Layout now comes from `_docstring.class_docstring`; what remains here is
    deriving each argument's type line and notes."""
    from ._docstring import (
        ClassParam,
        authored_tags,
        class_docstring,
        enum_param_desc,
        group_paragraphs,
    )

    summary = f"{tname} handle."
    body: list[str] = []
    tags: list[tuple[str, str]] = []
    if create_block is not None and create_block.brief:
        summary = create_block.brief
        body = group_paragraphs(create_block.body)
        tags = authored_tags(create_block.tags, [close_fn] if close_fn else [])
    params: list[ClassParam] = []
    for a in create_args:
        n = a["name"]
        ann = _pyi_arg_ann(a, enum_reg)
        # gh-2703: the clause a method arg's entry carries too, from one
        # spelling of the value (`_arg_doc_default`).
        type_line = defaulted_ann(f"{n} : {ann}", _arg_doc_default(a))
        notes: list[str] = []
        # gh-1499: a create_arg's manifest `doc`, as written, outranks the
        # header `@param` -- the order an object's init param has (gh-1493).
        # It was accepted by `_keys` and read by nothing.
        authored = "\n".join(authored_doc_lines(str(a.get("doc") or "")))
        pdesc = create_block.param_desc(n) if create_block else None
        choices = enum_reg.get(a["enum"], []) if a.get("enum") else []
        # gh-2379: an enum arg's header `@param` describes the C int, so
        # when the arg has choices they replace it; the author's own `doc`
        # still stands.
        if authored or (pdesc and not choices):
            notes.append(authored or pdesc)
        if choices:
            notes.append(enum_param_desc(choices))
        params.append(ClassParam(type_line, tuple(notes)))
    return class_docstring(summary, body=body, params=params, tags=tags)


def _pyi_prop_doc(
    fname: str,
    ann: str,
    enum_name: str | None,
    enum_reg: dict[str, list[str]],
) -> str:
    """One-line property docstring text (no surrounding quotes).

    Includes enum choices when *enum_name* is set — the only content
    derivable without header parsing."""
    if enum_name:
        choices = enum_reg.get(enum_name, [])
        if choices:
            choice_str = ", ".join(f'``"{c}"``' for c in choices)
            return f"{fname} ({ann}); one of {choice_str}."
    return f"{fname} ({ann})."


class PyFace(NamedTuple):
    """A handle method's Python-facing shape, as BOTH doc faces need it.

    `sig` and `ann` build the `.pyi` signature; `doc_call` is the one-line
    summary's call form; `py_params` is what a numpy `Parameters` block
    documents.

    Extracted (gh-1113) rather than copied. The runtime `__doc__` needs the
    same annotation the stub prints, and jm has paid for a second copy of a
    shape chain twice already in this file: gh-1116 was `_emit_method` and
    `render_pyi` classifying a method independently and disagreeing about
    `error`, and gh-1118 was the same split leaving three shapes unvalidated.
    One reader, one answer.
    """

    sig: str
    ann: str
    doc_call: str
    py_params: "list[tuple[str, str]]"


#: What jm's own `close` says, on BOTH faces. It had two texts —
#: `"close() -> None"` in the method table and "Release the handle and free
#: resources." in the stub — which the gh-1113 parity test caught the moment
#: it started comparing them. Not a big disagreement; it is just the kind
#: that has no reason to exist once one place owns the answer.
CLOSE_DOC = "Release the handle and free resources."

#: gh-2346: what a handle that publishes a capsule adds. Once its pointer
#: was lent, close() only marks it closed, so the teardown -- and the
#: status a `close_fn` reports -- waits for dealloc.
CLOSE_DOC_LENT = (
    " Once its `_capsule` has been taken, close() only marks it closed: the"
    " teardown waits until the last borrower lets go (gh-2346), so a file or"
    " socket it holds is not released here, and a status the close function"
    " would report is not raised."
)


def close_doc(cfg: dict, module: str) -> str:
    """The handle's ``close()`` docstring, one text for both faces."""
    return CLOSE_DOC + (
        CLOSE_DOC_LENT if C.published_capsule(cfg, module) else ""
    )


def _arg_array_ann(a: dict) -> str:
    """The ``.pyi`` annotation of one array ``arg`` of a handle method.

    gh-1724: the one helper every face calls, of the arg's DECLARED type. This
    said ``NDArray[Any]`` for every array although the binding converts to the
    declared dtype; a ``writable`` arg is the caller's buffer (gh-1733).
    """
    return T.array_param_annotation(
        str(a["type"]), writable=truthy(a.get("writable"))
    )


def py_face(m: dict, enums: "dict | None" = None) -> PyFace:
    """The Python-facing shape of one handle method.

    Every parameter is named and placed by `py_args`, the order the binding
    parses in, so the stub cannot offer a keyword the binding refuses
    (gh-2207).
    """
    enums = enums or {}
    name = m["name"]
    margs = list(m.get("args", []))
    returns = m.get("returns")
    arrays = [a for a in margs if str(a.get("type", "")).endswith("[]")]
    writable_out = [a for a in arrays if truthy(a.get("writable"))]
    ret_arr = bool(returns) and str(returns).endswith("[]")
    if returns == "bytes":
        # (f) scalar/string args -> bytes (len from handle, gh-565).
        sig = "self" + "".join(
            f", {a['name']}: " + _pyi_arg_ann(a, enums) for a in margs
        )
        ann = "bytes"
        doc_call = f"{name}({', '.join(a['name'] for a in margs)})"
    elif writable_out and ret_arr:
        # (d) execute(x, out[, scalars...]) -> ndarray.
        # Declared names, not a hardcoded x/out: gh-582 makes this shape
        # keyword-capable as soon as it carries scalars, so the stub's
        # parameter names are what a caller types — they must match the
        # kwlist. Order matches the binding's: x, out, then the scalars
        # (see _emit_method's (d) branch for why out precedes them).
        _d_in, _d_out, *_d_scalars = py_args(m)
        # gh-1724: each array arg by the one helper, of its declared type.
        sig = (
            f"self, {_d_in['name']}: {_arg_array_ann(_d_in)}"
            f", {_d_out['name']}: {_arg_array_ann(_d_out)}"
        )
        for a in _d_scalars:
            dflt = a.get("default")
            sig += f", {a['name']}: {_pyi_arg_ann(a, enums)}"
            if dflt is not None:
                sig += " = ..."
        ann = "NDArray[Any]"
        _d_names = [_d_in["name"], _d_out["name"]] + [
            a["name"] for a in _d_scalars
        ]
        doc_call = f"{name}({', '.join(_d_names)})"
    elif ret_arr and not arrays and m.get("out_len_fn"):
        # (e) render(overrides_json) / at(snr, seed) -> ndarray (len from handle)
        # Joined after `self` as (f) is: with no args, `"self, " + ""` was
        # a dangling comma, and the `/` below would make it a syntax error.
        sig = "self" + "".join(
            f", {a['name']}: " + _pyi_arg_ann(a, enums) for a in margs
        )
        ann = "NDArray[Any]"
        doc_call = f"{name}({', '.join(a['name'] for a in margs)})"
    elif ret_arr and not arrays:
        # (c) read(n[, args...]) -> ndarray, the count named as the binding
        # names it, then every argument the binding passes through behind
        # it (gh-2211), a `default` shown as `= ...`.
        _c_rest = margs[1:]
        sig = f"self, {_count_name(m)}: int" + "".join(
            f", {a['name']}: {_pyi_arg_ann(a, enums)}"
            + (" = ..." if a.get("default") is not None else "")
            for a in _c_rest
        )
        ann = "NDArray[Any]"
        _c_doc = [_count_name(m)] + [
            f"{a['name']}={a['default']}"
            if a.get("default") is not None
            else a["name"]
            for a in _c_rest
        ]
        doc_call = f"{name}({', '.join(_c_doc)})"
    elif arrays:
        # (b) x[, scalars] -> scalar / None; a trailing `default` shows as
        # `= ...` (gh-178 review #6). gh-2207: the array is named as declared,
        # never `x` -- the binding's kwlist takes the declared name.
        _b_arr, *_b_scalars = py_args(m)
        parts = ["self", f"{_b_arr['name']}: {_arg_array_ann(_b_arr)}"] + [
            f"{s['name']}: {_pyi_arg_ann(s, enums)}"
            + (" = ..." if s.get("default") is not None else "")
            for s in _b_scalars
        ]
        sig = ", ".join(parts)
        ann = _pyi_scalar(returns) if returns else "None"
        # Inline actual scalar defaults in the docstring summary.
        scalar_doc = [_b_arr["name"]] + [
            f"{s['name']}={s['default']}"
            if s.get("default") is not None
            else s["name"]
            for s in _b_scalars
        ]
        doc_call = f"{name}({', '.join(scalar_doc)})"
    elif margs:
        # (a) scalar / path args -> scalar / None; a `default` shows as
        # `= ...` (#319). A path arg is `str` (gh-565); an `error` status
        # method returns None (the int rc is consumed as the raise trigger).
        sig = "self, " + ", ".join(
            f"{a['name']}: {_pyi_arg_ann(a, enums)}"
            + (" = ..." if a.get("default") is not None else "")
            for a in margs
        )
        ann = _pyi_scalar(returns) if returns else "None"
        arg_doc = [
            f"{a['name']}={a['default']}"
            if a.get("default") is not None
            else a["name"]
            for a in margs
        ]
        doc_call = f"{name}({', '.join(arg_doc)})"
    else:
        sig = "self"
        ann = _pyi_scalar(returns) if returns else "None"
        doc_call = f"{name}()"
    # gh-1116: asked ONCE, outside the chain. Inside it, this was the
    # `elif margs:` branch's question alone, and the branch beside it gave
    # the opposite answer to the same declaration.
    if raises_instead_of_returning(m):
        ann = "None"
    # gh-2212: a binding that takes no keywords (`METH_VARARGS` alone) has a
    # positional-only signature, and says so with `/`, or a type checker
    # accepts `write(iq=...)`, which raises `TypeError`. Asked of the flags
    # the method table registers, never re-derived here.
    sig = positional_only(sig[len("self, ") :], method_flags(m), "self")
    return PyFace(
        sig,
        ann,
        doc_call,
        [
            (
                a["name"],
                # gh-2703: the default on the type line, as a create_arg's
                # and an object method param's (gh-2679) carry it. The
                # one-line form's call already inlined it; a `Parameters`
                # entry, on both faces, said only the type.
                _arg_array_ann(a)
                if str(a.get("type", "")).endswith("[]")
                else defaulted_ann(
                    _pyi_arg_ann(a, enums), _arg_doc_default(a)
                ),
            )
            for a in py_args(m)
        ],
    )


def method_doc_lines(
    m: dict, doc_blocks: "dict | None", enums: "dict | None" = None
) -> "list[str]":
    """The ``.pyi`` docstring of handle method *m*, at method-body indent.

    `render_pyi` writes it under the method's signature, and gh-2103's
    `_docstring.manifest_docs_with_sections` asks it whether a row's `doc`
    gets a generated numpy section beside it: a method with no params and a
    ``None`` return does not, so its `doc` duplicates nothing.
    """
    name = m["name"]
    _face = py_face(m, enums)
    ann, doc_call = _face.ann, _face.doc_call
    # Header prose (from the method's C `fn` Doxygen) upgrades the one-line
    # stub to a full numpy docstring — @param/@return prose plus a runnable
    # @code doctest. Python-facing args only: an array arg is NDArray, the
    # rest map through _pyi_arg_ann (gh-374).
    m_block = _method_block(doc_blocks, m.get("fn"), name)
    # gh-1111: an `error = "<category>"` method raises, and said so
    # nowhere on this face -- `grep -c Raises` on a handle stub returned
    # 0, so `drain(self, timeout_ms: int = ...) -> None` read as a call
    # that cannot fail. The section comes from the same pair the binding
    # raises with, so the documented class cannot drift from the emitted
    # one. A declared raise is enough on its own to earn the full numpy
    # form: without it the one-line stub is unchanged byte-for-byte, which
    # is what keeps `jm status --check` quiet on every existing project.
    _raises = _diagnostics.raises_doc(m, handle=True)
    # gh-1113: `doc` was read on the runtime face and dropped here, so a
    # manifest-declared summary reached `help()` and never the stub --
    # gh-1118's shape (a key honoured on one face) in the documentation
    # layer. Found by comparing the two faces rather than by reading
    # either one.
    _override = str(m.get("doc", ""))
    if m_block is not None or _raises or _override:
        from ._docstring import render_numpy_doc

        return render_numpy_doc(
            m_block,
            name,
            _face.py_params,
            ann,
            override=_override,
            authored_doc=_override,
            indent=8,
            raises=_raises,
        )
    return ["        " + docstring_literal(f"{doc_call} -> {ann}.")]


def render_pyi(
    cfg: dict, module: str, doc_blocks: dict[str, str] | None = None
) -> str:
    """Render a class-shaped ``<leaf>.pyi`` for a handle module.

    Emits the class, its ``__init__`` signature (from ``create_args``), each
    method, each decoded-getter property, and (when enabled) ``__enter__`` /
    ``__exit__`` / ``close`` — with numpy-style docstrings. Defaults and enum
    choices are surfaced in the class ``Parameters`` block from the manifest
    (gh-306/gh-374).

    *doc_blocks* maps a C function name to the raw Doxygen block extracted from
    the vendored backing header (see :func:`_docstring.extract_doc_blocks`). When
    supplied, header prose flows into the stub: the ``create_fn``'s ``@brief``
    becomes the class summary, a method ``fn``'s ``@brief``/``@param``/``@return``
    (plus any ``@code`` block, which becomes a runnable ``Examples`` doctest)
    documents that method, and a single-field getter's ``@brief`` documents its
    property. An empty/absent map reproduces the pre-enrichment stub exactly
    (gh-374)."""
    # Where the import head goes, laid out once the body is known (gh-2571).
    _HEAD = "\0import head"
    doc_blocks = doc_blocks or {}
    tname = C.handle_type_name(cfg, module)
    C.handle_backing(cfg, module)
    mp = C.module_paths(module)
    enum_reg = C.enums(cfg)
    create_args = C.handle_create_args(cfg, module)

    lines = [
        f"# {mp.leaf}.pyi — type stubs for the {module} handle extension.",
        "#",
        f"# Generated by just-makeit (gh-306). `{tname}` is a typed CPython",
        f"# class over an opaque {C.handle_type(cfg, module)} resource handle.",
        # gh-1499: `[module.X] doc`, the module's docstring, as a plain
        # module renders it; `render_ext` puts the same text in `m_doc`.
        *module_docstring_lines(cfg, module),
        # gh-2571: the import head, laid out by `_stubs.import_head` once
        # the body below says whether it needs `os`.
        _HEAD,
        "",
        # A handle type is Py_TPFLAGS_DEFAULT (never BASETYPE), so it cannot be
        # subclassed at runtime; @final tells the type checker so — and clears
        # stubtest's "cannot be subclassed / is a disjoint base" mismatches.
        "@final",
        f"class {tname}:",
    ]

    # Class-level docstring: summary + body from the create_fn's Doxygen (when
    # the backing header documents it), then a Parameters block (defaults + enum
    # choices + any header @param prose). `tp_doc` is derived from the same
    # lines (gh-1499).
    lines.extend(_class_doc_lines(cfg, module, doc_blocks))

    # __init__ from create_args (docstring lives on the class above).
    init_params = []
    for a in create_args:
        ann = _pyi_arg_ann(a, enum_reg)
        if "default" in a or truthy(a.get("kwonly")):
            init_params.append(f"{a['name']}: {ann} = ...")
        else:
            init_params.append(f"{a['name']}: {ann}")
    # gh-1131: `f"(self, {ip})"` with no create_args rendered
    # `def __init__(self, ) -> None`. Valid Python and plainly wrong, and the
    # same empty-join shape as the kwlist above -- the `.pyi` face of one bug.
    ip = ", ".join(["self"] + init_params)
    lines.append(f"    def __init__({ip}) -> None: ...")

    # methods — one of the four shapes (a)-(d) (see _emit_method).
    for m in C.handle_methods(cfg, module):
        _face = py_face(m, C.enums(cfg))
        lines.append(f"    def {m['name']}({_face.sig}) -> {_face.ann}:")
        lines.extend(method_doc_lines(m, doc_blocks, C.enums(cfg)))

    # decoded-getter properties (a writable_fn field also gets a setter).
    for g in C.handle_getters(cfg, module):
        # A single-field getter's @brief documents its one property; a
        # multi-field struct getter carries one @brief for the whole struct,
        # which cannot name each field, so those stay manifest-synthesized
        # (gh-374 — the same header-vs-manifest split views_module documents).
        g_fields = g.get("fields", [])
        g_block = (
            _method_block(doc_blocks, g.get("fn"), None)
            if len(g_fields) == 1
            else None
        )
        for f in g_fields:
            enum_name: str | None = f.get("enum")
            ann = "str" if enum_name else _pyi_scalar(f["type"])
            doc = _field_summary(g_block, f, enum_reg)
            lines.append("    @property")
            lines.append(f"    def {f['name']}(self) -> {ann}:")
            # gh-1499: a manifest `doc` outranks both, laid out as written;
            # `render_getsets` puts the same text on the runtime getset.
            authored = authored_doc_lines(_field_doc(cfg, module, g, f))
            refusing = _field_setter_doc(
                cfg, module, g, f, doc_blocks, runtime=False
            )
            if refusing:
                # gh-2214: a setter that may refuse documents what it raises.
                lines.extend(refusing)
            elif authored:
                lines.extend(authored_docstring(authored, 8))
            else:
                lines.append("        " + docstring_literal(doc))
            if f.get("writable_fn"):
                lines.append(f"    @{f['name']}.setter")
                lines.append(
                    f"    def {f['name']}(self, value: {ann}) -> None: ..."
                )

    # gh-794: the borrowed-pointer capsule. `Any` is what gh-432's capsule
    # params and gh-788 gap 4's producing property already annotate to, so all
    # three faces of one pointer read alike.
    _cap_pyi = C.published_capsule(cfg, module)
    if _cap_pyi:
        lines.append("    @property")
        lines.append("    def _capsule(self) -> Any:")
        lines.append(
            "        "
            + docstring_literal(
                f"Borrowed `{_cap_pyi}` capsule for this handle.\n\n"
                f"        Pass it (or this object) wherever a `{_cap_pyi}`\n"
                "        capsule is accepted. It never frees the handle, and it\n"
                "        keeps this object alive; it is valid until the handle\n"
                "        is closed."
            )
        )

    # serializable state triplet (gh-403).
    if C.is_serializable(cfg, module):
        lines.append("    def state_bytes(self) -> int:")
        lines.append(
            "        " + docstring_literal("Serialized state size in bytes.")
        )
        lines.append("    def get_state(self) -> bytes:")
        lines.append(
            "        "
            + docstring_literal(
                "Serialize the handle's mutable state to bytes."
            )
        )
        # gh-2212: `METH_O`, so the blob is positional-only.
        lines.append(
            "    def set_state("
            f"{positional_only('blob: bytes', SET_STATE_FLAGS, 'self')})"
            " -> None:"
        )
        _ss_rows = C.set_state_status_errors(cfg, module)
        if _ss_rows:
            # gh-2470: the declared rows, as the binding raises them.
            lines += set_state_doc(_ss_rows)
        else:
            lines.append("        " + docstring_literal(SET_STATE_SUMMARY))

    # RAII surface.
    lines.append("    def close(self) -> None:")
    lines.append("        " + docstring_literal(close_doc(cfg, module)))
    if C.handle_context(cfg, module):
        lines += _gluedoc.context_pyi(tname)
    lines.append("")

    # Module-level factories (alternate constructors, gh-565): free functions
    # that build a fresh handle via an alt create_fn and return the typed class.
    for f in C.handle_factories(cfg, module):
        ips = list(f.get("init_params", []))
        sig = ", ".join(
            f"{a['name']}: {_pyi_arg_ann(a, enum_reg)}" for a in ips
        )
        # gh-2212: the flags the factory table registers decide the `/`.
        sig = positional_only(sig, FACTORY_FLAGS)
        lines.append(f"def {f['name']}({sig}) -> {tname}:")
        lines.extend(_factory_doc_lines(cfg, module, f))
        lines.append("")

    # gh-623: a path annotates `str | os.PathLike`, which needs `import os`.
    # A handle carries paths on four surfaces (create-arg, method, factory,
    # alt-ctor), so decide from the rendered text rather than re-deriving which
    # ones have one — a new path surface then cannot forget to declare itself.
    from ._stubs import _NUMPY_IMPORT_LINES, _uses_literal, import_head

    at = lines.index(_HEAD)
    lines[at : at + 1] = import_head(
        future=["from __future__ import annotations"],
        std=[
            # gh-2736: an enum arg annotates `Literal[...]`, asked of the
            # text as `os` is below.
            "from typing import Any, final"
            + (", Literal" if _uses_literal("\n".join(lines)) else ""),
            "import os"
            if any(_coerce.PATH_PY_TYPE in ln for ln in lines)
            else "",
        ],
        third=_NUMPY_IMPORT_LINES,
    )

    # gh-747: the same door every other `.pyi` producer goes through. Without
    # it a long signature stays long — doppler's `sample_clock.pyi:69` was a
    # 97-column `def track(...)` that splits cleanly at its top-level commas.
    from ._pyfmt import reflow_pyi
    from ._stubs import prune_stub_imports

    return reflow_pyi("\n".join(prune_stub_imports(lines)))


# ── materialization (driven by jm apply's _replay; mirrors _capsule) ──────────


def _backing_doc_blocks(
    cfg: dict, module: str, project_root: Path | None
) -> dict[str, str]:
    """Parse Doxygen from the module's vendored backing header, keyed by fn.

    The vendored resource lives under the *real* project's ``native/inc``, not
    the pristine replay scaffold (a ``c_deps`` header is never re-materialized),
    so this reads from *project_root*. Returns ``{}`` when the header is absent
    or *project_root* is unknown, which reproduces the un-enriched stub exactly
    (gh-374)."""
    header_rel = C.handle_header(cfg, module)
    if not header_rel or project_root is None:
        return {}
    hp = INC.resolve(Path(project_root), header_rel)
    if not hp.exists():
        return {}
    from ._docstring import extract_doc_blocks

    return extract_doc_blocks(hp.read_text(encoding="utf-8"))


def materialize(
    cfg: dict, root: Path, module: str, project_root: Path | None = None
) -> None:
    """Write a handle module's generated files into *root* (a project tree).

    Emits the binding ``<cname>_ext.c``, the module ``CMakeLists.txt``, and the
    ``.pyi`` stub, then wires ``add_subdirectory`` into the top ``CMakeLists.txt``
    under the ``# ── Modules`` sentinel. Mirrors ``_capsule.materialize`` — the
    handle shape has no ``_core`` / per-object scaffolding either.

    *project_root* points at the real project so the ``.pyi`` can pick up
    Doxygen from the vendored backing header (gh-374); it defaults to *root*
    for a direct materialize."""
    from ._init import _write

    require_scope_names(arg_scopes(cfg, module))  # gh-1525
    pkg = C.project_name(cfg)
    mp = C.module_paths(module)
    out_pkg = C.handle_package_resolved(cfg, module)
    doc_blocks = _backing_doc_blocks(cfg, module, project_root or root)

    _write(
        INC.src_path(root, mp.cname, cfg) / f"{mp.cname}_ext.c",
        # gh-1113: the SAME blocks the `.pyi` below is rendered from. They
        # were computed here and handed to one face only, so the header's
        # prose reached the stub and stopped.
        render_ext(cfg, module, doc_blocks),
    )
    _write(
        INC.src_path(root, mp.cname, cfg) / "CMakeLists.txt",
        render_cmake(cfg, module),
    )
    _write(
        root / "src" / pkg / out_pkg / f"{mp.leaf}.pyi",
        render_pyi(cfg, module, doc_blocks),
    )

    # Wire the top CMakeLists add_subdirectory (Modules sentinel) through
    # _module.run's own writer, as _capsule.materialize does (gh-1985).
    from ._libwiring import MODULES_SENTINEL, splice_cmake_component

    splice_cmake_component(
        root, pkg, mp.cname, [], sentinel=MODULES_SENTINEL, owner=cfg
    )
