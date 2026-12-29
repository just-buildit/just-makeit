"""_context/_state.py — state init helpers and make_state_ctx().

Builds the struct-fields, getter/setter, and init-parse portions of the
rendering dict.
"""

from __future__ import annotations

import re

from .. import _coerce, _ctorsig, _inflight
from .. import _config as C
from .._report import Refusal
from .. import _csym as CSYM
from .._docstring import (
    defaulted_ann,
    docstring_lines,
    docstring_literal,
    WHY_PARAM_DOC,
    enum_param_desc,
    struct_member_doc,
    render_numpy_doc,
    render_runtime_doc,
    scaffold_create_note,
)
from ._diagnostics import WHY_C_ARG, WHY_C_PARAM, WHY_DECL
from .._pyfmt import call_lines, reflow_comment, str_assign_lines
from ._parse import (
    _build_ml_doc,
    borrow_view_c as _borrow_view_c,
    capsule_unwrap_c as _capsule_unwrap_c,
    scalar_arg_c as _scalar_arg_c,
)
from .. import _types as T
from .._types import default_type_error as _default_type_error
from .._types import (
    c_param_list,
    _CTYPE_META,
    _ARRAY_DTYPE,
    _CTYPE_TO_NPY,
    _CTYPE_TO_DTYPE,
    is_array_param_type,
    array_param_ndim,
    array_elem_ctype,
    is_string_enum_type,
    string_enum_choices,
    string_enum_constants,
    parse_array_type,
    scalar_py_annotation,
)
from ._types import (
    _NP_DTYPE_ENUM,
    _ROUNDING_KINDS,
    _c_held_default,
    _c_set_val,
    _py_default,
    _py_eq,
    doc_default,
    _py_sample_val,
)


def py_new(head: str, parts: "list[str]", tail: str = "") -> str:
    """A Python statement constructing the object, held to 79 columns.

    *head* is the statement up to the class's ``(`` (``"    obj = Fir("``),
    *parts* its ``py_create_parts``. gh-2514: a long class or parameter name
    put ``obj = <Class>(<param>=...)`` past 79 columns, and the ones
    ``ruff format`` broke differed by width; :func:`_pyfmt.call_lines`
    explodes it one argument per line, the layout ruff keeps at any width.

    >>> py_new("    obj = Fir(", ["n=4"])
    '    obj = Fir(n=4)'
    """
    return call_lines(head, parts, tail)


def py_new_slots(Component: str, parts: "list[str]") -> "dict[str, str]":
    """The template slots that construct the object, one per placement.

    The test and benchmark templates write the statement at a fixed indent
    and head; each is rendered here, through :func:`py_new`, so the width it
    is held to counts the indent it sits at (gh-2514).

    >>> py_new_slots("Fir", ["n=4"])["py_new_obj_8"]
    '        obj = Fir(n=4)'
    """
    return {
        "py_new_obj_4": py_new(f"    obj = {Component}(", parts),
        "py_new_obj_8": py_new(f"        obj = {Component}(", parts),
        "py_new_return_4": py_new(f"    return {Component}(", parts),
    }


def accessor_block(csym: str, fn: str, doc_blocks: "dict | None"):
    """The authored :class:`DoxyBlock` for accessor *fn*, or ``None``.

    gh-684. A state accessor is generated, but jm declares it in the sacred
    header, so an author can document it there like any other function -- and
    until now nothing read it: both faces printed a canned string the header
    could not override, and they did not even agree with each other (the stub
    said "Return current gain.", the method table said "Get gain.").

    ``_object._load_doc_blocks`` has already dropped jm's own accessor
    templates (``Get current gain.``, ``Set gain.``), so an un-authored header
    yields ``None`` here and both faces keep their canned text -- which is what
    keeps a freshly scaffolded project idempotent.

    *csym* is the component's C symbol stem (``_csym.stem``, gh-1591): the
    block is keyed by the accessor's C name, which is the stem's.
    """
    return (doc_blocks or {}).get(f"{csym}_{fn}")


def accessor_canned(
    fn: str, canned: str, doc_blocks: "dict | None", csym: str
) -> str:
    """The fallback text for accessor *fn* when its header says nothing.

    gh-671: prefer the backing field's own trailing ``/**<`` over jm's canned
    string. A state accessor exists to read one struct field, and that field is
    where a C author most naturally documents it — so ``double gain; /**<
    Linear output gain. */`` should reach ``help(obj.get_gain)`` rather than
    "Get gain.".

    Below an authored accessor ``@brief`` (the caller checks that first), so
    nothing already documented changes; this only replaces the name stub.

    gh-1300: read from the component's own state struct, named by its C
    symbol stem *csym* (gh-1591). A same-named field of any struct its header
    includes used to answer instead.
    """
    field = fn.split("_", 1)[1] if "_" in fn else fn
    return struct_member_doc(doc_blocks, f"{csym}_state_t", field) or canned


def state_accessor_vars(
    state_vars: "list[tuple[str, str, str]]",
) -> "tuple[list[tuple[str, str, str]], list[tuple[str, str, int]]]":
    """The state fields that get accessors: ``(scalars, arrays)``.

    The one table behind the accessors (gh-2928). `make_state_ctx` renders
    the C wrappers, the ``PyMethodDef`` rows and the standalone stub from
    it, and the module stub writer (`_stubs._obj_stub`) the members it
    declares, so neither can hold a field the other does not.

    A scalar of a supported type gets ``get_<name>`` / ``set_<name>``, a
    fixed-length array those and ``get_<name>_view``. Any other field gets
    none.

    Examples
    --------
    >>> state_accessor_vars(
    ...     [("g", "double", "1.0"), ("taps", "float[4]", "0")]
    ... )
    ([('g', 'double', '1.0')], [('taps', 'float', 4)])
    """
    scalars = [v for v in state_vars if v[1] in _CTYPE_META]
    arrays: "list[tuple[str, str, int]]" = []
    for name, ct, _ in state_vars:
        parsed = parse_array_type(ct)
        if parsed:
            arrays.append((name, parsed[0], parsed[1]))
    return scalars, arrays


def state_accessor_stubs(
    scalar_vars: list[tuple[str, str, str]],
    array_info: list[tuple[str, str, int]],
    csym: str,
    doc_blocks: "dict | None" = None,
) -> str:
    """`.pyi` method stubs for a component's state get_/set_ accessors.

    The single source of truth for the accessor stubs, so the standalone
    `<obj>.pyi` (via ``make_state_ctx``) and the module-aggregated
    ``<module>.pyi`` (via ``_stubs._obj_stub``) cannot drift. The module
    generator historically emitted *none* of these, so every module object's
    ``get_<v>()``/``set_<v>()`` were importable at runtime yet absent from the
    stub — invisible to a type checker (caught by the stub-conformance gate).

    ``scalar_vars`` are ``(name, ctype, default)``; ``array_info`` are
    ``(name, elem_ctype, size)`` for fixed-length array state. Returns the
    block (leading/trailing newline) ready to splice, or ``""`` when there is
    nothing to expose.
    """

    def _doc(fn: str, py_params, ret_ann: str, canned: str) -> list[str]:
        """Docstring lines for one accessor: header when authored, else canned."""
        blk = accessor_block(csym, fn, doc_blocks)
        if blk is None:
            _canned = accessor_canned(fn, canned, doc_blocks, csym)
            return ["        " + docstring_literal(_canned)]
        return render_numpy_doc(blk, fn, py_params, ret_ann, indent=8)

    stub_groups: list[str] = []
    for name, ct, _ in scalar_vars:
        py_type = scalar_py_annotation(ct)
        stub_groups.append(
            "\n".join(
                [
                    f"    def get_{name}(self) -> {py_type}:",
                    *_doc(
                        f"get_{name}", [], py_type, f"Return current {name}."
                    ),
                    "",
                    f"    def set_{name}(self, value: {py_type}) -> None:",
                    *_doc(
                        f"set_{name}",
                        [("value", py_type)],
                        "None",
                        f"Set {name}.",
                    ),
                ]
            )
        )
    for name, elem_ct, size in array_info:
        py_type = _CTYPE_META[elem_ct]["py_type"]
        stub_groups.append(
            "\n".join(
                [
                    f"    def get_{name}(self) -> NDArray[{py_type}]:",
                    # The blank line was never emitted: kept so.
                    "        "
                    + docstring_literal(
                        f"Return a copy of {name}"
                        f" (length {size}, dtype {py_type})."
                    ),
                    f"    def get_{name}_view(self) -> NDArray[{py_type}]:",
                    *docstring_lines(
                        [
                            f"Return a read-only view of {name}.",
                            "",
                            "        Backed by the component's internal"
                            " state buffer.",
                            "        **Do not use after destroy().**",
                            "        ",
                        ],
                        "        ",
                    ),
                    "",
                    # gh-1724: an input array, spelled by the one helper.
                    f"    def set_{name}(self, value:"
                    f" {T.array_param_annotation(elem_ct)}) -> None:",
                    "        "
                    + docstring_literal(
                        f"Set {name} from a {py_type} array of length {size}."
                    ),
                ]
            )
        )
    return "\n" + "\n\n".join(stub_groups) + "\n" if stub_groups else ""


# ---------------------------------------------------------------------------
# _build_no_state_init_ctx
# ---------------------------------------------------------------------------


def _stub_body(
    body: str, params: str, read: "set[str] | frozenset[str]" = frozenset()
) -> str:
    """*body*, then the line silencing each parameter it leaves unread.

    gh-1857: the body of a scaffolded constructor -- its ``<<IMPLEMENT>>``
    marker, or the state assignments jm can make on its own -- reads only
    the parameters in *read*; the rest wait for the author, and say so with
    `_ctorsig.suppress_unread` rather than warn under ``-Wextra``.

    Examples
    --------
    >>> print(_stub_body("    obj->k = k;", "const float *h, size_t n, int k",
    ...                  {"k"}))
        obj->k = k;
        (void)h; (void)n;
    >>> _stub_body("    obj->k = k;", "int k", {"k"})
    '    obj->k = k;'
    """
    return "\n".join(
        x for x in (body, _ctorsig.suppress_unread(params, read)) if x
    )


#: The ``@param`` line every scaffolded constructor documents its trailing
#: ``const char **why`` with (gh-2552) -- the text `reconcile_param_docs`
#: gives the same parameter of an authored docblock (gh-1722).
WHY_PARAM_DOC_LINE = f" * @param why  {WHY_PARAM_DOC}"


def _with_why_local(ctx: dict, create_why: bool) -> dict:
    """*ctx* with the ``_why`` local declared ahead of every create() call.

    gh-2552. Under ``create_why`` each constructor call the binding makes
    passes `WHY_C_ARG`; the local it points at is declared once, at the head
    of ``array_args_parse_block`` -- the first slot of ``tp_init`` that can
    hold a call (an ``optional`` array's constructor choice is made there)
    and the one before ``create_line``, which holds every other.

    Examples
    --------
    >>> _with_why_local({"array_args_parse_block": ""}, True)
    {'array_args_parse_block': '    const char *_why = NULL;\\n'}
    >>> _with_why_local({"array_args_parse_block": ""}, False)
    {'array_args_parse_block': ''}
    """
    if create_why:
        ctx["array_args_parse_block"] = f"    {WHY_DECL}\n" + ctx.get(
            "array_args_parse_block", ""
        )
    return ctx


def _two_dispatches(component: str, first: str, second: str) -> str:
    """Why two per-call constructor choices on one object are refused.

    gh-1825. A dtype dispatch (``real_type`` / ``real_create_fn``) and an
    ``optional`` array (``create_fn``) each pick the constructor per call,
    from one array. Two of them -- of either kind, in either order -- would
    need a constructor per combination, and the generated ``tp_init`` would
    build with one and overwrite it with the other (gh-1005 found that pair
    for two ``optional`` arrays, which keeps its own wording).

    Examples
    --------
    >>> "'taps' and 'bank'" in _two_dispatches("fir", "taps", "bank")
    True
    """
    return (
        f"'{component}': array init-params '{first}' and '{second}' each"
        " select a constructor per call (real_type/real_create_fn, or"
        " optional = true).\n"
        "  Dispatch picks ONE constructor, so two of them have no combined"
        " meaning. Dispatch on one array; declare the others"
        ' default = "[]" in place of their real_type/real_create_fn or'
        " optional = true -- omitted, they reach the constructor as NULL,"
        " their length or extents 0."
    )


def _build_no_state_init_ctx(
    component: str,
    Component: str,
    params: list[tuple],
    array_args: list[tuple[str, str]] = (),
    init_post_parse_impl: str = "",
    create_blk=None,
    create_fn: "str | None" = None,
    *,
    csym: str,
    create_why: bool = False,
    seed_defaults: "dict[str, str] | None" = None,
) -> dict[str, str]:
    """Build the init-parse context keys for a --no-state object.

    Handles three kinds of init-params in addition to --array-arg:

    * Array-typed  (``type = "float _Complex[]"`` or ``"float _Complex[][]"``)
      — required positional numpy arrays.  1-D params expand to
      ``(const T *name, size_t name_len)``; 2-D params expand to
      ``(const T *name, size_t name_dim0, size_t name_dim1)`` and add a
      ``PyArray_NDIM`` shape check in the generated binding.

    * String-enum  (``type = "string_enum:a,b,c,d"``)
      — a choice string parsed and mapped to an ``int`` index (or the
      choice's bound C constant) before being forwarded to the C
      constructor.  Covers any C enum the caller exposes as human-readable
      names.  With a ``default`` it is an optional keyword; with none it is
      REQUIRED (gh-2743): parsed before the PyArg ``|``, and shown with no
      ``= ...`` in the ``.pyi``.  The C smoke test and bench seed it with
      the same choice the Python tests pass (gh-2565).

    * Path         (``type = "path"``, gh-515)
      — a required positional ``str | os.PathLike`` coerced through
      ``PyUnicode_FSConverter`` (the ``O&`` form) into a borrowed ``PyBytes``;
      C receives a ``const char *`` it must COPY during the call.  A filesystem
      path has no sensible default, so it is never an optional keyword.

    * Scalar       (any type in ``_CTYPE_META``)
      — optional keyword with a default value; existing behaviour.

    Ordering in kwlist / C signature:
      --array-arg first, then array init-params, then string-enum,
      then scalars.

    create_fn (gh-504) overrides the C constructor create_line calls;
    None ⇒ ``<component>_create``. A view never takes the dtype /
    optional-array dispatch paths (its generator rejects array-dispatch
    parents).

    Dispatch (gh-1825/1826/1827): a ``real_type`` array is acquired at the
    top level like every other array, with ``_<name>_real`` recording which
    dtype the caller passed, and ``create_line`` -- after every array's
    locals -- calls ``real_create_fn`` or create(). Every constructor besides
    create() (``real_create_fn``, an ``optional`` array's ``create_fn``) is
    in ``alt_create_decls`` / ``alt_create_impls``, so the scaffold declares
    and stubs it beside create() and the tree builds untouched.
    """
    _create = CSYM.create_name(csym, create_fn)
    # gh-122: `{init-param name: the default of the state var it shares a
    # name with}` -- a seed for a parameter that has no default of its own.
    _seeds: dict[str, str] = dict(seed_defaults or {})
    # ── Classify params ───────────────────────────────────────────────────

    arr_ip: list[tuple[str, str, int, str]] = []
    str_enum_ip: list[tuple[str, list[str], str]] = []
    # gh-1450: the C constant each choice binds to, when its `[[enum]]`
    # declares `enumerators`; absent, the choice's position is the value.
    _str_enum_consts: dict = {}
    # gh-2743: the string-enum params with no default -- required.
    _str_enum_required: set[str] = set()
    scalar_ip: list[tuple] = []
    # gh-515: "path" is a pseudo-type — deliberately absent from _CTYPE_META —
    # so it must be classified before any `_CTYPE_META[ct]` lookup can run.
    path_ip: list[str] = []
    # gh-565: "bytes" is likewise a pseudo-type (opaque blob -> const void*,
    # size_t) — classified here for the same reason.
    bytes_ip: list[str] = []
    # gh-790: a foreign C pointer arriving as a named PyCapsule. Classified
    # off the `capsule` KEY rather than the type, because the type is the
    # pointer's own spelling (`dp_tlm_t *`) — deliberately not in
    # _CTYPE_META, since jm knows nothing about it beyond passing it along.
    # gh-805 §H: (name, ctype, capsule_name, nullable). `required` on the
    # manifest entry already meant "reject None"; it simply had no
    # contrasting branch, so both sides rejected it.
    capsule_ip: list[tuple[str, str, str, bool, str, str]] = []
    # gh-1224: `.pyi` import lines for `object`-referenced classes, in
    # declaration order and de-duplicated at render.
    object_imports: list[str] = []
    dispatch_meta: dict[str, tuple[str, str, str]] = {}
    opt_arr_ip: list[tuple[str, str, int, str, str]] = []
    # gh-611: a plain array with a declared default is genuinely optional —
    # parsed as a keyword defaulting to an empty array when omitted — rather
    # than hoisted as a mandatory positional ahead of every defaulted scalar.
    # Distinct from `opt_arr_ip`: that feature calls an alternate create_fn
    # when the array is supplied; this one always calls the same create_fn,
    # passing (NULL, 0) for the array when omitted.
    def_arr_ip: list[tuple[str, str, int, str]] = []
    # gh-1756: each array param's `str_hint`, by name, for every acquisition
    # below -- read through the one accessor every other face uses.
    _hints = {param[0]: _coerce.str_hint(param) for param in params}
    # gh-2004: and its gh-805 §C shape keys, through the same readers a
    # method's array uses. `_coerce.shape_key_errors` has refused at load
    # every value and every combination no path below could honour.
    _ranks = {param[0]: _coerce.array_rank(param) for param in params}
    _eps = {param[0]: _coerce.elements_per_sample(param) for param in params}
    _params_by_name = {param[0]: param for param in params}

    def _rank_guard(
        aname: str, cleanup: str, indent: str = "    ", implied: int = 0
    ) -> str:
        """gh-2004: *aname*'s rank guard, or "" when it declares no rank.

        *cleanup* releases what this path already holds besides the array
        itself, which the guard releases. It fails with ``return -1;``:
        this is a ``tp_init``, where a ``return NULL`` compiles and reports
        success. *implied* is the rank the type fixes when ``rank`` is
        undeclared -- 2 for a ``T[][]``, guarded either way; gh-2537 made a
        declared ``rank = [1, 2]`` the one value that widens it.
        """
        # gh-1999: with the elements_per_sample guard, through the one
        # emitter every acquisition site calls.
        return _coerce.array_shape_guard(
            _params_by_name[aname],
            f"{aname}_arr",
            cleanup.strip(),
            fail="return -1;",
            indent=indent,
            implied_rank=implied,
        )

    for param in params:
        name, ct, dflt = param[:3]
        dflt_raw = param[3] if len(param) > 3 else ""
        # gh-1099: refuse a `default` that is not a literal of its declared
        # type, before it is emitted verbatim into four places that each fail
        # differently and none of which names the manifest. Here rather than
        # at the four emitters because it is one question asked once, and the
        # earliest of those failures is a compiler error one command later.
        _dflt_err = _default_type_error(ct, dflt)
        if _dflt_err:
            raise Refusal(f"init_param '{name}': {_dflt_err}")
        real_type = param[4] if len(param) > 4 else ""
        real_create_fn_p = param[5] if len(param) > 5 else ""
        optional_flag = param[6] if len(param) > 6 else False
        alt_create_fn = param[7] if len(param) > 7 else ""
        required_flag = param[8] if len(param) > 8 else False
        capsule_flag = param[10] if len(param) > 10 else ""
        # gh-790: checked before every other branch. `dp_tlm_t *` is not an
        # array, not a pseudo-type and not in _CTYPE_META, so anything that
        # reaches the scalar fallback below KeyErrors on it.
        if capsule_flag:
            if dflt:
                raise ValueError(
                    f"'{component}': capsule init-param '{name}' cannot"
                    " declare a default. A foreign handle has no zero value"
                    " jm could invent. If C has one, name the expression"
                    ' that returns it: `default_raw = "<C expression>"`'
                    " (gh-3159). Without either, the argument is a required"
                    " positional (like 'path' and 'bytes')."
                )
            # gh-3159: left out takes this C expression, None stays NULL.
            # A param that refuses None has no such pair of answers.
            _raw = param[3] if len(param) > 3 else ""
            if _raw and required_flag:
                raise Refusal(
                    f"'{component}': capsule init-param '{name}' declares"
                    " both required = true and default_raw. `required` says"
                    " the argument must be passed and cannot be None;"
                    " `default_raw` says what leaving it out means. Drop"
                    " one (gh-3159)."
                )
            # gh-1224: slot 19 is the Python class an `object` reference
            # resolved to, and "" for a capsule declared the gh-790 way. It
            # rides along here rather than in a parallel dict because every
            # consumer below already indexes `_capsule_meta` by name, and a
            # second dict keyed the same way is the peer that drifts.
            _obj_cls = param[19] if len(param) > 19 else ""
            _obj_imp = param[20] if len(param) > 20 else ""
            if _obj_imp and _obj_imp not in object_imports:
                object_imports.append(_obj_imp)
            capsule_ip.append(
                (name, ct, capsule_flag, not required_flag, _obj_cls, _raw)
            )
        elif is_array_param_type(ct):
            elem_ct = array_elem_ctype(ct)
            ndim = array_param_ndim(ct)
            if optional_flag:
                # gh-1004: `optional` is *dispatch* — the array's presence
                # selects `create_fn` instead of `<comp>_create`. Without one
                # there is no second constructor to dispatch to, and the
                # emitter below interpolated the empty string into the call,
                # producing `self->handle = (args);` — a comma expression with
                # no callee, which does not compile. Silently, until someone
                # built the tree.
                if not alt_create_fn:
                    raise ValueError(
                        f"'{component}': array init-param '{name}' declares"
                        " optional = true with no create_fn. `optional` is"
                        " dispatch: it selects a DIFFERENT constructor when"
                        " the array is supplied, so it needs one to name.\n"
                        "  To make the array omittable instead, use default"
                        ' = "[]" in place of `optional` (and of any'
                        " real_type/real_create_fn) — an omitted argument then"
                        " reaches create() as NULL, its length or extents 0."
                    )
                # gh-1005: and dispatch does not compose. Each optional array
                # emits its own if/else assigning `self->handle`, so with two
                # the second overwrites the first: the caller's array is
                # discarded and the first allocation leaks. That one COMPILES,
                # which is why it went unnoticed. N arrays would need 2^N
                # constructors; the shape that actually scales is one create()
                # with a NULL/0 pair per absent array, which is what
                # `default = "[]"` already does.
                if dispatch_meta:
                    # gh-1825: an optional array beside a dtype dispatch is
                    # the same uncomposable pair, met in the other order.
                    raise Refusal(
                        _two_dispatches(
                            component, next(iter(dispatch_meta)), name
                        )
                    )
                if opt_arr_ip:
                    raise ValueError(
                        f"'{component}': array init-params"
                        f" '{opt_arr_ip[0][0]}' and '{name}' both declare"
                        " optional = true. Dispatch selects one constructor,"
                        " so two of them have no combined meaning — the"
                        " generated tp_init would build with one and then"
                        " overwrite it with the other.\n"
                        '  Declare them default = "[]" in place of'
                        " `optional` (and of any real_type/real_create_fn):"
                        " every absent array reaches create() as NULL, its"
                        " length or extents 0, in a single call, and any"
                        " number of them compose."
                    )
                opt_arr_ip.append(
                    (
                        name,
                        elem_ct,
                        ndim,
                        _CTYPE_TO_NPY[elem_ct],
                        alt_create_fn,
                    )
                )
            elif dflt:
                if real_type and real_create_fn_p:
                    raise ValueError(
                        f"'{component}': array init-param '{name}' cannot"
                        " combine a default with dtype dispatch"
                        " (real_type/real_create_fn)."
                    )
                if dflt != "[]":
                    raise ValueError(
                        f"'{component}': array init-param '{name}' declares"
                        f' default = {dflt!r}; only default = "[]" (empty'
                        " array) is supported."
                    )
                def_arr_ip.append(
                    (name, elem_ct, ndim, _CTYPE_TO_NPY[elem_ct])
                )
            else:
                arr_ip.append((name, elem_ct, ndim, _CTYPE_TO_NPY[elem_ct]))
                if real_type and real_create_fn_p:
                    # gh-1825: the dispatch acquires the array as 1-D -- its
                    # probe, its `<name>_len` and the shape check after it --
                    # while a 2-D array's call passes `<name>_dim0/_dim1`,
                    # which the dispatch never declared. Refused, not built.
                    if ndim == 2:
                        raise Refusal(
                            f"'{component}': array init-param '{name}' -- dtype"
                            " dispatch (real_type/real_create_fn) is only"
                            " supported for a 1-D array."
                        )
                    # gh-1825: and, like `optional` (gh-1005), it does not
                    # compose. Each dispatch picks one constructor per call,
                    # so two of them -- or one beside an `optional` array --
                    # would need a constructor per combination.
                    if dispatch_meta or opt_arr_ip:
                        raise Refusal(
                            _two_dispatches(
                                component,
                                [*dispatch_meta, *(o[0] for o in opt_arr_ip)][
                                    0
                                ],
                                name,
                            )
                        )
                    real_elem_ct = array_elem_ctype(real_type)
                    dispatch_meta[name] = (
                        real_elem_ct,
                        _CTYPE_TO_NPY[real_elem_ct],
                        real_create_fn_p,
                    )
        elif is_string_enum_type(ct):
            str_enum_ip.append((name, string_enum_choices(ct), dflt))
            _str_enum_consts[name] = string_enum_constants(ct)
            # gh-2743: no default means required. The first choice is an
            # accident of declaration order, not a default the author chose,
            # so omitting the argument is refused at the call boundary
            # rather than validated as `""` and refused after it.
            if not dflt or required_flag:
                _str_enum_required.add(name)
        elif ct == "path":
            path_ip.append(name)
        elif ct == "bytes":
            bytes_ip.append(name)
        else:
            scalar_ip.append((name, ct, dflt, dflt_raw, required_flag))

    # gh-1002: every array init-param derives a companion `<name>_len`, and
    # nothing stopped another param being declared with that exact name. Both
    # reached the signature, so `create()` was emitted with a parameter listed
    # twice — `obj_create(const uint8_t *sync, size_t sync_len, size_t
    # sync_len)`, a redefinition error in a file the author did not write, and
    # no diagnostic from the command that wrote it.
    #
    # The collision is easy to walk into: an array's extent and a generated
    # field's output length are genuinely different numbers, and `<name>_len`
    # is the obvious spelling for the second. So the message names the
    # occupied identifier rather than just refusing.
    _derived_lens = {
        f"{n}_len": n
        for n in [a[0] for a in arr_ip]
        + [a[0] for a in def_arr_ip]
        + [a[0] for a in opt_arr_ip]
    }
    for _p in params:
        _n = _p[0]
        if _n in _derived_lens:
            raise ValueError(
                f"'{component}': init-param '{_n}' collides with the length"
                f" parameter jm derives for the array init-param"
                f" '{_derived_lens[_n]}'. Both would be emitted into"
                f" create(), which is not valid C.\n"
                f"  Rename it — '{_derived_lens[_n]}_nbits',"
                f" '{_derived_lens[_n]}_count' — or drop it and use the"
                f" derived one, which already carries the array's element"
                f" count."
            )

    # gh-2945: the same collision made by hand -- a `derived` name that is
    # another parameter's, or one another array's `derived` already took.
    # Either puts one name into a prototype twice, which does not compile.
    _taken = {p[0]: f"init-param '{p[0]}'" for p in params}
    for _p in params:
        _n, _derived = _p[0], _p[12] if len(_p) > 12 else ""
        if not _derived or not is_array_param_type(_p[1]):
            continue
        for _e in [_derived] if isinstance(_derived, str) else _derived:
            if _e in _taken:
                raise Refusal(
                    f"'{component}': array init-param '{_n}' names '{_e}' in"
                    f" `derived`, which {_taken[_e]} already declares."
                    " create() takes each parameter name once; rename one."
                )
            _taken[_e] = f"the `derived` of '{_n}'"

    # gh-515: a path borrow must be released right after the C create() copies
    # it (gh-219). On the dtype-dispatch / optional-array paths create() is
    # emitted inside array_args_parse_block — several call sites, each in its
    # own brace scope — so there is no single place to put that release, and
    # generating the combination would leak. Reject it with an actionable error
    # instead of emitting subtly wrong C.
    if path_ip and (dispatch_meta or opt_arr_ip):
        raise ValueError(
            f"'{component}': a 'path' init-param cannot be combined with"
            " array-dispatch or optional-array init-params."
            f" Offending path param(s): {', '.join(path_ip)}."
            " Drop the path param, or pass the path through a separate"
            " setter/method instead."
        )
    # gh-565: a 'bytes' init-param is a positional opaque blob; the dtype-
    # dispatch / optional-array create() is emitted in array_args_parse_block's
    # own brace scopes, where routing the (ptr, len) pair is untested and has no
    # real use (doppler's Plan restore takes a bytes blob alone). Reject the
    # combination with an actionable error rather than emit unverified C.
    if bytes_ip and (dispatch_meta or opt_arr_ip):
        raise ValueError(
            f"'{component}': a 'bytes' init-param cannot be combined with"
            " array-dispatch or optional-array init-params."
            f" Offending bytes param(s): {', '.join(bytes_ip)}."
            " Pass the blob through a separate setter/method instead."
        )

    # --array-arg entries (dtype-string form)
    _aa = list(array_args)
    _aa_ctypes = [(_ARRAY_DTYPE[dt][0], _ARRAY_DTYPE[dt][1]) for _, dt in _aa]

    # ── C create() signature, Doxygen docs, and call args — TOML order ───

    _arr_meta: dict[str, tuple] = {
        n: (act, andim) for n, act, andim, _ in arr_ip
    }
    # gh-900: `{array name: C name of its length parameter}`. Present only for
    # a param declaring `derived`, which moves the length ahead of the data
    # pointer and names it — the shape an adopted C API often already has
    # (`hbdecim_create(size_t num_taps, const float *h)`). The C local is
    # still `<name>_len`, produced by `array_args_parse_block`; only the
    # declared parameter name and its position change.
    _derived_len: dict[str, str] = {
        p[0]: p[12] for p in params if len(p) > 12 and p[12]
    }
    _def_arr_meta: dict[str, tuple] = {
        n: (act, andim) for n, act, andim, _ in def_arr_ip
    }
    _str_enum_meta: dict[str, tuple] = {
        sn: (choices, sdflt) for sn, choices, sdflt in str_enum_ip
    }
    _scalar_meta: dict[str, tuple] = {
        n: (ct, dflt) for n, ct, dflt, *_ in scalar_ip
    }
    _opt_arr_names: frozenset[str] = frozenset(n for n, *_ in opt_arr_ip)
    # gh-1328 / gh-1335: ONE name for every C face, and for both branches
    # of a per-call dispatch.
    #
    # `opt_arr_ip` and `dispatch_meta` choose a constructor per call -- the
    # param-level `create_fn` when the array is supplied, this one when it is
    # not. That second branch named `<comp>_create` literally, so doppler's
    # `acq`, where `acq_create` does not exist at all, had the phantom
    # appended into its sacred `_core.c`.
    #
    # Threading only the DEFINITION and not these branches is worse than
    # neither: `_ext.c` then calls a symbol nothing defines. Both sides move
    # together or not at all.
    _c_render_name = _create
    _path_names: frozenset[str] = frozenset(path_ip)
    _bytes_names: frozenset[str] = frozenset(bytes_ip)
    _capsule_meta: dict[str, tuple[str, str, bool, str, str]] = {
        n: (ct, cn, nullable, cls, raw)
        for n, ct, cn, nullable, cls, raw in capsule_ip
    }

    # gh-266: split scalar init-params into required (no default — parsed as a
    # mandatory positional, *before* the PyArg `|`) and optional (the historic
    # behaviour, defaulted after `|`). Relative TOML order is preserved within
    # each group. PyArg_ParseTupleAndKeywords (and Python signatures) require
    # every required converter to precede the optionals, so required scalars sit
    # right after the required arrays and ahead of the optional kwargs.
    req_scalar_ip = [(n, ct, d, dr) for n, ct, d, dr, rq in scalar_ip if rq]
    opt_scalar_ip = [
        (n, ct, d, dr) for n, ct, d, dr, rq in scalar_ip if not rq
    ]

    # gh-422: within each of the required/optional PyArg groups, interleave
    # arrays / string-enums / scalars in their *original* TOML declaration
    # order rather than a fixed type-based sequence (array, then string-enum,
    # then scalar) — that fixed sequence silently hoisted a string_enum
    # param in front of any scalar declared ahead of it, breaking positional
    # construction. `_order` gives each param name its declared index;
    # ``required_entries``/``optional_entries`` are the (kind, name) pairs
    # for the kwlist/format-string/parse-args triplet, each sorted back into
    # that order — this mirrors what the ``sig_parts``/``call_parts`` loop
    # above already does correctly for the C ``create()`` signature.
    _order = {p[0]: i for i, p in enumerate(params)}
    # gh-515: a path is ALWAYS required-positional — a filesystem path has no
    # sensible default — so it joins required_entries, never optional_entries.
    required_entries = sorted(
        [("arr", n) for n, _, __, ___ in arr_ip]
        + [("scalar", n) for n, *_ in req_scalar_ip]
        + [("path", n) for n in path_ip]
        # gh-565: an opaque blob has no sensible default, so — like a path —
        # a bytes init-param is always a required positional.
        + [("bytes", n) for n in bytes_ip]
        # gh-790: same reasoning again. There is no object to build around a
        # handle that is not there, so a capsule is required -- unless its
        # `default_raw` says which one leaving it out means (gh-3159).
        + [("capsule", c[0]) for c in capsule_ip if not c[5]]
        # gh-2743: a string enum with no default is required, parsed
        # before the `|` like a required scalar.
        + [
            ("str_enum", n)
            for n, _, __ in str_enum_ip
            if n in _str_enum_required
        ],
        key=lambda e: _order[e[1]],
    )
    optional_entries = sorted(
        [
            ("str_enum", n)
            for n, _, __ in str_enum_ip
            if n not in _str_enum_required
        ]
        + [("opt_arr", n) for n, *_ in opt_arr_ip]
        + [("def_arr", n) for n, *_ in def_arr_ip]
        + [("scalar", n) for n, *_ in opt_scalar_ip]
        + [("capsule", c[0]) for c in capsule_ip if c[5]],
        key=lambda e: _order[e[1]],
    )
    _req_scalar_meta: dict[str, tuple] = {
        n: (ct, d, dr) for n, ct, d, dr in req_scalar_ip
    }
    _opt_scalar_meta: dict[str, tuple] = {
        n: (ct, d, dr) for n, ct, d, dr in opt_scalar_ip
    }
    _str_enum_by_name: dict[str, tuple] = {
        n: (choices, sdflt) for n, choices, sdflt in str_enum_ip
    }
    # gh-1096: `{param name: the C type it is DECLARED with}`. Present only
    # for a param carrying `c_type`; `_ctor_c_type` decides whether the
    # override is legal for the type jm would otherwise render.
    _ctype_override: dict[str, str] = {
        p[0]: p[13] for p in params if len(p) > 13 and p[13]
    }
    # gh-1105: `{param name: the value generated tests construct it with}`.
    _example_values: dict[str, str] = {
        p[0]: p[14] for p in params if len(p) > 14 and p[14]
    }

    _scalar_raw: dict[str, str] = {n: dr for n, _, __, dr, ___ in scalar_ip}

    def _py_seed(ct: str, value: str) -> str:
        """The Python seed for a required scalar: *value*, or the type's zero
        when there is none or Python cannot spell it (gh-266, gh-1488)."""
        if not value or T.is_c_only_default(ct, value):
            value = _CTYPE_META[ct]["zero"]
        return _py_default(ct, value)

    def _str_enum_seed(name: str) -> str:
        """The choice generated tests construct string-enum *name* with.

        gh-2565: one answer for the C smoke test, the C bench and the Python
        tests, so every face builds the same object. An ``example_value``
        naming a choice (a quoted Python string, as the Python tests pass
        it verbatim) wins, as it does for a scalar (gh-1105); then the
        declared ``default``, which is what the binding applies when the
        argument is omitted. A required param (gh-2743: no default) has no
        such value, and any choice is a valid one to construct with, so it
        is the first: the C enum's zero, which the C seed always was.
        """
        choices, sdflt = _str_enum_by_name[name]
        ex = _example_values.get(name, "").strip()
        if len(ex) > 1 and ex[0] == ex[-1] and ex[0] in "\"'":
            if ex[1:-1] in choices:
                return ex[1:-1]
        return sdflt or choices[0]

    def _str_enum_c_seed(name: str) -> str:
        """The C value of :func:`_str_enum_seed` -- what the binding hands
        ``create()`` for that choice: its bound constant (gh-1450), else its
        index. The same mapping the binding's ``strcmp`` chain makes."""
        choices, _ = _str_enum_by_name[name]
        consts = _str_enum_consts.get(name)
        i = choices.index(_str_enum_seed(name))
        return consts[i] if consts else str(i)

    sig_parts: list[str] = []
    doc_parts: list[str] = []
    call_parts: list[str] = []
    # gh-2564: `(param name, C seed)` per create() argument, in prototype
    # order -- one entry per PARAMETER, which an array's pointer and length
    # (``NULL, 0``) are together. The name is None for the trailing `why`.
    # `c_create_args` joins the seeds; `jm app` reads the pairs, so the
    # call it writes takes every parameter the prototype declares and puts
    # a parsed flag where it has one.
    c_create_parts_ordered: "list[tuple[str | None, str]]" = []

    for (name, dt), (ct, __) in zip(_aa, _aa_ctypes):
        disp = ct
        sig_parts.append(f"const {disp} *{name}, size_t {name}_len")
        doc_parts.append(
            f" * @param {name}  Input {dt} array (length passed as {name}_len)."
        )
        call_parts.append(
            f"(const {disp} *)PyArray_DATA({name}_arr), {name}_len"
        )
        c_create_parts_ordered.append((name, "NULL, 0"))

    def _array_parts(
        pname: str, adisp: str, andim: int, omittable: bool = False
    ):
        """``(signature, @param doc, call, C seed)`` for one array, its
        elements typed *adisp*.

        gh-1827: one rule for both constructors a dtype dispatch names, so
        ``real_create_fn``'s prototype differs from ``create()``'s in the
        element type and nothing else.

        gh-2945: and one rule for a required array and an *omittable* one
        (``default = "[]"``), of either rank. The defaulted branch wrote its
        own 1-D signature, so it had no 2-D form and dropped ``derived``.
        The two differ only in that the omittable array's data pointer is
        ``NULL`` when the caller passed none, and its ``@param`` says so;
        its length or extents are locals the acquisition zeroes.
        """
        data = f"(const {adisp} *)PyArray_DATA({pname}_arr)"
        omitted = ""
        if omittable:
            data = f"{pname}_arr ? {data} : NULL"
            omitted = (
                "; omitted -> NULL, 0 x 0"
                if andim == 2
                else "; omitted -> empty"
            )
        if andim == 2:
            # gh-1097: the extents are already here and already passed;
            # `derived` only decides what they are CALLED. The C locals
            # keep jm's names, so nothing downstream of the call changes
            # — the same split gh-900 made for the 1-D length.
            _ext = _ctor_extent_names(
                pname, _derived_len.get(pname, ""), andim
            )
            return (
                f"const {adisp} *{pname}, "
                + ", ".join(f"size_t {e}" for e in _ext),
                f" * @param {pname}  Input {adisp} 2-D array"
                f" (shape: {_ext[0]} x {_ext[1]}{omitted}).",
                f"{data}, {pname}_dim0, {pname}_dim1",
                "NULL, 0, 0",
            )
        if pname in _derived_len:
            # gh-900: length first, and named. The value is still the
            # `{pname}_len` local — only the declared parameter's name and
            # position differ, so nothing downstream of the call changes.
            # gh-2409: through the one reading of `derived` the 2-D branch
            # above uses, so the list spelling (`derived = ["nx"]`, gh-1097's
            # form) names the extent rather than reaching the prototype as
            # `size_t ['nx']`, and a list naming more extents than the array
            # has is refused, naming the param.
            (_dname,) = _ctor_extent_names(pname, _derived_len[pname], 1)
            return (
                f"size_t {_dname}, const {adisp} *{pname}",
                f" * @param {_dname}  Number of {adisp} elements in"
                f" {pname}.\n"
                f" * @param {pname}  Input {adisp} array"
                f" (length passed as {_dname}{omitted}).",
                f"{pname}_len, {data}",
                "0, NULL",
            )
        return (
            f"const {adisp} *{pname}, size_t {pname}_len",
            f" * @param {pname}  Input {adisp} array"
            f" (length passed as {pname}_len{omitted}).",
            f"{data}, {pname}_len",
            "NULL, 0",
        )

    # gh-1827: `(index into sig/doc/call_parts, the real-typed parts)` for
    # the one dtype-dispatched array, if any.
    _real_slot: "tuple[int, tuple] | None" = None
    for param in params:
        pname = param[0]
        param[1]
        param[2] if len(param) > 2 else ""
        if pname in _opt_arr_names:
            continue
        if pname in _arr_meta or pname in _def_arr_meta:
            # gh-611: a defaulted array's C signature is a required array's;
            # only the call and the `@param` know it may be omitted.
            act, andim = _arr_meta.get(pname) or _def_arr_meta[pname]
            _sig, _doc, _call, _seed = _array_parts(
                pname, act, andim, omittable=pname in _def_arr_meta
            )
            if pname in dispatch_meta:
                # gh-1827: the real constructor's parameter list is this one
                # with the dispatched array's element type swapped, built by
                # the same rule -- never a text replace on the rendered list.
                _real_slot = (
                    len(sig_parts),
                    _array_parts(pname, dispatch_meta[pname][0], andim),
                )
            sig_parts.append(_sig)
            doc_parts.append(_doc)
            call_parts.append(_call)
            c_create_parts_ordered.append((pname, _seed))
        elif pname in _str_enum_meta:
            choices, _ = _str_enum_meta[pname]
            # gh-1096: the Python face is unchanged — a choice STRING,
            # validated to this index. Only the declared C type moves.
            sig_parts.append(
                f"{_ctor_c_type(pname, _ctype_override.get(pname, ''), 'int')}"
                f" {pname}"
            )
            doc_parts.append(
                f" * @param {pname}  Enum index; 0={choices[0]}"
                + (
                    f"…{len(choices) - 1}={choices[-1]}."
                    if len(choices) > 1
                    else "."
                )
            )
            call_parts.append(pname)
            # gh-2565: the choice the Python tests construct with -- the
            # declared default when there is one -- not index 0, which built
            # a different object than the binding's default one.
            c_create_parts_ordered.append((pname, _str_enum_c_seed(pname)))
        elif pname in _path_names:
            # gh-515/gh-219: C sees a borrowed `const char *` valid only for the
            # duration of the call — the callee must copy it before returning.
            sig_parts.append(f"{_coerce.PATH_C_TYPE}{pname}")
            doc_parts.append(
                f" * @param {pname}  Filesystem path"
                " (borrowed; copy it before returning)."
            )
            call_parts.append(_coerce.path_call_expr(pname))
            # The zero-seeded C smoke/bench create() passes NULL — jm cannot
            # invent a valid path (see _unseedable_required).
            c_create_parts_ordered.append((pname, "NULL"))
        elif pname in _bytes_names:
            # gh-565: an opaque blob expands to a `(const void *, size_t)` pair,
            # like a 1-D array. The buffer is borrowed for the call's duration
            # (y#); the callee must copy it before returning.
            sig_parts.append(
                f"{_coerce.BYTES_C_TYPE}{pname}, size_t {pname}_len"
            )
            doc_parts.append(
                f" * @param {pname}  Opaque byte buffer"
                f" (length passed as {pname}_len; borrowed, copy before"
                " returning)."
            )
            call_parts.append(_coerce.bytes_call_exprs(pname))
            # The zero-seeded C smoke/bench create() passes an empty buffer —
            # jm cannot invent a valid blob (see _unseedable_required).
            c_create_parts_ordered.append((pname, "NULL, 0"))
        elif pname in _capsule_meta:
            # gh-790: C sees the plain pointer. The capsule is purely the
            # Python-side transport, so the create() signature is what the
            # author would have written by hand and the C smoke test can call
            # it directly.
            _cap_ct, _cap_name, _cap_nullable, _, _cap_raw = _capsule_meta[
                pname
            ]
            _cap_disp = _cap_ct
            if not _cap_disp.endswith("*"):
                _cap_disp += " "
            sig_parts.append(f"{_cap_disp}{pname}")
            doc_parts.append(
                f" * @param {pname}  Borrowed handle from another module"
                f" (Python: the {_cap_name} capsule, or an object exposing"
                " it as ._capsule). Not owned; do not free."
                # gh-805 §H: say so in the sacred header too. NULL is a value
                # the author's create() must then handle, and the header is
                # where they read its contract.
                + (" May be NULL (Python: None)." if _cap_nullable else "")
                + (f" Left out in Python: {_cap_raw}." if _cap_raw else "")
            )
            call_parts.append(pname)
            # The zero-seeded C smoke/bench create() passes NULL — jm has no
            # way to conjure a foreign handle (see _unseedable_required) --
            # or the binding's own default, as a scalar's does (gh-2556).
            c_create_parts_ordered.append((pname, _cap_raw or "NULL"))
        else:
            ct_s, dflt_s = _scalar_meta[pname]
            sig_parts.append(
                f"{_ctor_c_type(pname, _ctype_override.get(pname, ''), ct_s)}"
                f" {pname}"
            )
            # A required scalar has no default; the @param note says so, and the
            # generated smoke test seeds it with the type's zero (the stub ctor
            # does not validate, so it still builds green) — gh-266.
            req_s = not dflt_s
            doc_parts.append(
                f" * @param {pname}  {pname}"
                + (" (required)." if req_s else f" (default: {dflt_s}).")
            )
            call_parts.append(pname)
            # gh-1105: the C smoke test and bench construct with the same
            # value the Python tests do, so a constructor that refuses the
            # type's zero is exercised identically on both faces.
            # gh-2556: a `default_raw` is the binding's default, so it is the
            # C seed too; the type's zero built a different object (0 dB-Hz
            # where the default is NaN).
            c_create_parts_ordered.append(
                (
                    pname,
                    _example_values.get(pname, "")
                    or dflt_s
                    or _scalar_raw[pname]
                    or _seeds.get(pname, "")
                    or _CTYPE_META[ct_s]["zero"],
                )
            )

    # gh-2552: `create_why`'s trailing `const char **why`, LAST -- after
    # every init param -- in the prototype, the binding's call and the C
    # seed alike. Appended to the parts, so every constructor built from
    # them (create() and gh-1827's alternates) takes it, and a refusal from
    # any of them reaches the one `create_fail_block`.
    if create_why:
        sig_parts.append(WHY_C_PARAM)
        doc_parts.append(WHY_PARAM_DOC_LINE)
        call_parts.append(WHY_C_ARG)
        c_create_parts_ordered.append((None, "NULL"))

    # gh-1072: one rule for "an empty C parameter list reads `void`", shared
    # with every prototype `_render` emits. These two sites already join the
    # COMPLETE list, so nothing here changes — the point is that the rule
    # cannot be re-spelled locally, which is how it went wrong there.
    create_params = c_param_list(sig_parts)
    create_param_docs = (
        "\n".join(doc_parts)
        or " * @param (none)  Caller is responsible for all state management."
    )

    # ── kwlist / locals / parse format ────────────────────────────────────

    # gh-2992: the one list of the constructor's keywords, in order. The
    # kwlist is built from it, and so is the class docstring's `Parameters`.
    ctor_names = [
        *(name for name, _ in _aa),
        *(name for _, name in required_entries),
        *(name for _, name in optional_entries),
    ]
    init_kwlist = ", ".join([*(f'"{n}"' for n in ctor_names), "NULL"])

    local_lines: list[str] = [
        f"    PyObject *{name}_obj = NULL;" for name, _ in _aa
    ] + [
        f"    PyObject *{name}_obj = NULL;"
        for kind, name in required_entries
        if kind == "arr"
    ]
    # Only the --array-arg entries are pre-seeded here: they occupy the leading
    # "O" slots of required_fmt unconditionally. Every required_entries
    # converter — array, scalar or path alike — is appended by the loop below,
    # in declared order, so parse_args lines up with the format string.
    parse_args: list[str] = [f"&{name}_obj" for name, _ in _aa]
    post_lines: list[str] = []
    # gh-2220: each scalar's format char, as the parse slot answered it
    # beside the address it wrote; the format strings below read it here.
    scalar_fmt: dict[str, str] = {}

    def _emit_scalar(name: str, ct: str, dflt: str, dflt_raw: str) -> str:
        """Declare a scalar init-param's C local(s) and return its PyArg ref.

        Through the one tuple-parse slot, ``_parse.scalar_arg_c`` (gh-2220):
        a ``parse_type`` scalar parses into a ``_raw`` local that a
        post-parse line narrows to the real type, a ``size_t`` into an object
        converted through ``__index__``, and everything else straight into
        the typed local. This spelled the first and last itself, so a
        ``size_t`` kept the masking ``K`` after the slot dropped it.
        Required params carry an empty ``dflt`` — the seed value is
        irrelevant since PyArg always overwrites it — so the slot falls back
        to the type's zero to keep the declaration valid C.

        ``dflt_raw`` (gh-1099) is the C-constant spelling: text jm emits
        unchanged and never tries to render as a Python literal. It was already
        consulted here, but **only on the ``parse_type`` branch** — so
        ``default_raw`` worked on a ``size_t`` and was silently dropped on an
        ``int``, which then fell back to the type's zero. Both branches now
        read it, which is what lets `_types.default_type_error` point an
        author at it for any scalar rather than for some of them.
        """
        # gh-2144: a range refusal runs after PyArg has made every path
        # borrow, so it releases them, as the str-enum refusal does.
        decl, fmt, addr, conv = _scalar_arg_c(
            name,
            ct,
            dflt,
            fail="".join(f"{_coerce.path_release(p)} " for p in path_ip)
            + "return -1;",
            default_raw=dflt_raw,
        )
        local_lines.append(decl)
        if conv:
            post_lines.append(conv)
        scalar_fmt[name] = fmt
        return addr

    def _emit_str_enum(name: str) -> str:
        """Declare *name*'s choice-string local, queue its validation, and
        return its PyArg address.

        One emitter for a required string enum (gh-2743, before the ``|``)
        and a defaulted one (after it). A defaulted local starts at its
        default, which PyArg leaves in place when the argument is omitted; a
        required one starts NULL, which PyArg always overwrites.
        """
        choices, sdflt = _str_enum_by_name[name]
        seed = "NULL" if name in _str_enum_required else f'"{sdflt}"'
        local_lines.append(f"    const char *{name}_str = {seed};")
        enum_lines = [f"    int {name} = 0;"]
        _consts = _str_enum_consts.get(name)
        for i, choice in enumerate(choices):
            kw = "if" if i == 0 else "else if"
            val = _consts[i] if _consts else i
            enum_lines.append(
                f'    {kw} (strcmp({name}_str, "{choice}") == 0)'
                f" {name} = {val};"
            )
        choices_str = ", ".join(f'\\"{c}\\"' for c in choices)
        enum_lines += [
            "    else {",
            f'        PyErr_Format(PyExc_ValueError, "{name} must be one of'
            f" {choices_str}, got '%s'\", {name}_str);",
        ]
        # gh-515/gh-219: every path borrow is already parsed by the time
        # the enum check runs, so bail out through a release (mirrors
        # _handle._init_fsfree).
        enum_lines += [f"        {_coerce.path_release(p)}" for p in path_ip]
        enum_lines += [
            "        return -1;",
            "    }",
        ]
        post_lines.extend(enum_lines)
        return f"&{name}_str"

    def _emit_capsule(name: str) -> None:
        """Parse, unwrap and own capsule init-param *name*.

        One emitter for both groups (gh-3159): a handle with a
        ``default_raw`` is parsed after the PyArg ``|``, and everything
        else about it is what a required one's is.
        """
        # gh-790: parses as a plain object, then unwraps AFTER PyArg —
        # the same two-step the method path uses, through the same
        # emitter. It must run before any array acquisition so a failed
        # unwrap has nothing to release.
        _cap_ct, _cap_name, _cap_nullable, _, _cap_raw = _capsule_meta[name]
        local_lines.append(f"    PyObject *{name}_obj = NULL;")
        parse_args.append(f"&{name}_obj")
        # gh-515/gh-219, same rule the str_enum check above follows: by
        # the time this runs, PyArg's `O&` has already produced a path
        # borrow (PyUnicode_FSConverter returns a NEW reference), so every
        # bail-out has to release it. A bare `return -1` here leaked one
        # bytes object per rejected construction — invisible in a test that
        # only checks the exception, which is why it survived review.
        _cap_fail = (
            "{ "
            + "".join(f"{_coerce.path_release(p)} " for p in path_ip)
            + "return -1; }"
            if path_ip
            else "return -1;"
        )
        post_lines.append(
            _capsule_unwrap_c(
                name,
                _cap_ct,
                _cap_name,
                f"{name}_obj",
                _cap_fail,
                # gh-805 §H: this was hard-coded False, so `required` had
                # no contrasting branch and the key was inert. doppler's
                # capture borrows a clock whose NULL *means* "no time base
                # stated" — the sidecar then omits the keys rather than
                # fabricating a sample rate into a file that outlives the
                # process — and the Python face could not say it.
                allow_none=_cap_nullable,
                omitted=_cap_raw,
            )
        )
        # gh-790, and the half that is easy to forget by hand: the C
        # pointer is BORROWED, so this object must keep the Python owner
        # alive for its own lifetime. Without it the producer can be
        # collected the instant the constructor returns — the capsule's
        # pointer dangles and the next call is a use-after-free with
        # nothing at the crash site naming the cause.
        #
        # Py_XSETREF, not a bare assignment: __init__ is callable twice
        # on the same object, and the second call would otherwise leak
        # the first owner.
        #
        # gh-3159: a defaulted handle left out has no Python owner. The
        # pointer is C's own, so nothing is kept and nothing is freed.
        _incref = "Py_XINCREF" if _cap_raw else "Py_INCREF"
        post_lines.append(
            f"    {_incref}({name}_obj);\n"
            f"    Py_XSETREF(self->_{name}_owner, {name}_obj);"
        )

    # Required scalars are parsed before the optional kwargs (str-enum, optional
    # array, optional scalar), matching their position ahead of the PyArg `|`
    # — but, per gh-422, in TOML declaration order relative to any required
    # arrays, not array-always-first.
    #
    # Every kind appends here so the argument order matches required_fmt, which
    # is built from this same sequence. Hoisting the arrays ahead of the loop
    # (as jm did before gh-515) desynchronised the two whenever a required
    # scalar or path was declared first: the format said "iO" while the args
    # were (&arr_obj, &scalar), so PyArg wrote an int through a PyObject * —
    # and with a path's `O&` it read the address of a PyObject * as the
    # converter function pointer.
    for kind, name in required_entries:
        if kind == "arr":
            parse_args.append(f"&{name}_obj")
        elif kind == "scalar":
            ct, dflt, dflt_raw = _req_scalar_meta[name]
            parse_args.append(_emit_scalar(name, ct, dflt, dflt_raw))
        elif kind == "path":
            # gh-515: one `O&` converter — path_addr() expands to the two
            # comma-separated PyArg items that form expects.
            local_lines.append("    " + _coerce.path_decl(name))
            parse_args.append(_coerce.path_addr(name))
        elif kind == "str_enum":
            # gh-2743: a string enum with no default.
            parse_args.append(_emit_str_enum(name))
        elif kind == "bytes":
            # gh-565: one `y#` converter fills the (buffer, length) pair —
            # bytes_addr() is the two comma-separated PyArg items. No release:
            # `y#` borrows the buffer for the call's duration.
            local_lines.extend(
                "    " + line for line in _coerce.bytes_decl(name)
            )
            parse_args.append(_coerce.bytes_addr(name))
        elif kind == "capsule":
            _emit_capsule(name)

    # Optional string-enum / array / scalar kwargs, in TOML declaration
    # order (gh-422). (gh-244: a parse_type scalar such as size_t seeds its
    # `_raw` local from dflt_raw, then dflt, then the type's parse_zero —
    # handled in _emit_scalar.)
    for kind, name in optional_entries:
        if kind == "str_enum":
            parse_args.append(_emit_str_enum(name))
        elif kind == "opt_arr":
            local_lines.append(f"    PyObject *{name}_obj = NULL;")
            parse_args.append(f"&{name}_obj")
        elif kind == "def_arr":
            # gh-611: same Python-level parse as opt_arr (optional PyObject*,
            # NULL default) — the array conversion below fills in an empty
            # array rather than dispatching to an alternate create_fn.
            local_lines.append(f"    PyObject *{name}_obj = NULL;")
            parse_args.append(f"&{name}_obj")
        elif kind == "capsule":
            _emit_capsule(name)  # gh-3159
        else:  # "scalar"
            ct, dflt, dflt_raw = _opt_scalar_meta[name]
            parse_args.append(_emit_scalar(name, ct, dflt, dflt_raw))

    if init_post_parse_impl:
        post_lines.append(init_post_parse_impl.rstrip())

    init_locals = "\n".join(local_lines)
    init_post_parse = ("\n".join(post_lines) + "\n") if post_lines else ""

    # Required converters (before the PyArg `|`): positional arrays and
    # required scalars, interleaved in declared order (gh-422).
    required_fmt = "O" * len(_aa) + "".join(
        # gh-790: a capsule takes the same plain "O" an array does — what
        # differs is the post-parse unwrap, not the parse.
        "O"
        if kind in ("arr", "capsule")
        else "s"
        if kind == "str_enum"
        else _coerce.path_fmt()
        if kind == "path"
        else _coerce.bytes_fmt()
        if kind == "bytes"
        else scalar_fmt[name]
        for kind, name in required_entries
    )
    optional_fmt = "".join(
        "s"
        if kind == "str_enum"
        else "O"
        if kind in ("opt_arr", "def_arr", "capsule")
        # gh-1271: an optional `const char *` seeded NULL takes `z`, so a
        # caller can say None where the manifest said NULL -- the slot's
        # answer, through `_types.param_fmt`.
        else scalar_fmt[name]
        for kind, name in optional_entries
    )
    if optional_fmt:
        init_parse_fmt = required_fmt + "|" + optional_fmt
    else:
        # All-required (or empty): no `|` at all — e.g. "kk" for two required
        # size_t params, or "|" when the ctor takes nothing.
        init_parse_fmt = required_fmt or "|"

    init_parse_args = ", ".join(parse_args)
    create_call_args = ", ".join(call_parts)

    # gh-1827: every constructor the binding may call besides create() -- a
    # dtype dispatch's `real_create_fn` and an optional array's `create_fn`
    # -- as `{name: (C parameter list, @param docs, when it is called, the
    # call's argument list)}`. The scaffold declares each in the sacred
    # header and stubs it in `_core.c`, as it does create(); `_ext.c` calls
    # it with the argument list built from the same parts, so the prototype
    # and the call cannot disagree.
    alt_ctors: dict[str, tuple[str, str, str, str]] = {}
    if _real_slot is not None:
        _ri, (_rsig, _rdoc, _rcall, _) = _real_slot
        _rname = next(iter(dispatch_meta))
        _rect, _, _rfn = dispatch_meta[_rname]

        def _at_real(parts: "list[str]", part: str) -> "list[str]":
            return parts[:_ri] + [part] + parts[_ri + 1 :]

        alt_ctors[_rfn] = (
            c_param_list(_at_real(sig_parts, _rsig)),
            "\n".join(_at_real(doc_parts, _rdoc)),
            f"{_rname} arrives as a {_rect} array (dtype dispatch)",
            ", ".join(_at_real(call_parts, _rcall)),
        )
    for oname, oact, ondim, _, oalt_fn in opt_arr_ip:
        _lead = (
            [f"{oname}_dim0", f"{oname}_dim1"]
            if ondim == 2
            else [f"{oname}_len"]
        )
        alt_ctors[oalt_fn] = (
            c_param_list(
                [f"size_t {e}" for e in _lead]
                + [f"const {oact} *{oname}"]
                + sig_parts
            ),
            "\n".join(
                [
                    f" * @param {oname}"
                    + (
                        f"  Input {oact} 2-D array (shape: {oname}_dim0 x"
                        f" {oname}_dim1)."
                        if ondim == 2
                        else f"  Input {oact} array (length {oname}_len)."
                    )
                ]
                + doc_parts
            ),
            f"{oname} is supplied (optional array)",
            ", ".join(
                _lead
                + [f"(const {oact} *)PyArray_DATA({oname}_arr)"]
                + call_parts
            ),
        )
    alt_create_decls = "".join(
        f"\n\n/**\n"
        f" * @brief Create a {component} instance when {when}.\n"
        f" *\n"
        f" * The binding calls this instead of {_create}().\n"
        f"{docs + chr(10) if docs else ''}"
        f" * @return Heap-allocated state, or NULL on allocation failure.\n"
        f" * @note {scaffold_create_note(f'{csym}_destroy')}\n"
        f" */\n"
        f"{csym}_state_t *{fn}({sig});"
        for fn, (sig, docs, when, _) in alt_ctors.items()
    )
    alt_create_impls = "".join(
        f"\n\n{csym}_state_t *\n"
        f"{fn}({sig})\n"
        f"{{\n"
        f"    {csym}_state_t *obj = calloc(1, sizeof(*obj));\n"
        f"    if (!obj)\n"
        f"        return NULL;\n"
        + _stub_body(
            f"    /* <<IMPLEMENT: initialise state when {when} >> */", sig
        )
        + "\n    return obj;\n}"
        for fn, (sig, _, when, __) in alt_ctors.items()
    )

    # gh-515/gh-219: PyArg may fail *after* an earlier O& converter already
    # produced a path borrow, so the failure path releases too. Py_XDECREF is
    # NULL-safe, so this is also correct when the converter never ran.
    if path_ip:
        _releases = "".join(
            f"        {_coerce.path_release(p)}\n" for p in path_ip
        )
        _parse_fail = f"    {{\n{_releases}        return -1;\n    }}\n"
    else:
        _parse_fail = "        return -1;\n"
    if (
        _aa
        or arr_ip
        or str_enum_ip
        or opt_arr_ip
        or def_arr_ip
        or scalar_ip
        or path_ip
        or bytes_ip
        or capsule_ip
    ):
        init_parse_block = (
            f"    static char *kwlist[] = {{{init_kwlist}}};\n"
            f"{init_locals}\n"
            f"\n"
            f"    if (!PyArg_ParseTupleAndKeywords(args, kwds,"
            f' "{init_parse_fmt}", kwlist,\n'
            f"                                     {init_parse_args}))\n"
            f"{_parse_fail}"
            f"{init_post_parse}"
        )
    else:
        init_parse_block = "    (void)args;\n    (void)kwds;\n"

    # ── array_args_parse_block (FROM_OTF) ─────────────────────────────────

    aapb_lines: list[str] = []
    allocated: list[str] = []
    # gh-611: a def_arr's `{name}_arr` may stay NULL (omitted) — tracked
    # separately so its cleanup/final-decref use the NULL-safe Py_XDECREF
    # rather than the unconditional Py_DECREF `allocated` gets.
    maybe_allocated: list[str] = []

    # gh-515/gh-219: array coercion runs *after* PyArg has already produced any
    # path borrow, so every `return -1` bailout here must release it too or the
    # PyBytes leaks. (The dispatch / optional-array branches below cannot be
    # reached with a path param — that combination is rejected above.)
    #
    # gh-1835: every exit below owes what is held AT THAT POINT, and says so
    # through `_held`, the one place that is spelled -- the optional-array
    # branches built their own and left the arrays out.
    def _held() -> str:
        return _coerce.held_release(
            [f"{n}_arr" for n in (*allocated, *maybe_allocated)],
            path_ip,
            [f"{n}_arr" for n in maybe_allocated],
        )

    for (name, _), (ct, npy_enum) in zip(_aa, _aa_ctypes):
        cleanup = _held()
        aapb_lines.append(
            f"    PyArrayObject *{name}_arr ="
            f"\n        {_coerce.array_arg(f'{name}_obj', npy_enum, 'NPY_ARRAY_C_CONTIGUOUS', name)};\n"
            f"    if (!{name}_arr) {{{cleanup} return -1; }}\n"
            f"    size_t {name}_len = (size_t)PyArray_SIZE({name}_arr);\n"
        )
        allocated.append(name)

    for aname, act, andim, anpy in arr_ip:
        cleanup = _held()
        if aname in dispatch_meta:
            real_ect, real_npy, d_create_fn = dispatch_meta[aname]
            # gh-1825: this block only ACQUIRES the array, at the top level
            # like every other one; the call is `create_line`'s, after every
            # array's locals exist. Calling the constructor in here used
            # `<other>_arr` / `<other>_len` before a later array declared them.
            #
            # gh-1826: the probe only asks which dtype the caller meant, so its
            # failure is not the argument's error -- it is cleared, and the
            # acquisition below, the same `jm_array_arg` every other array
            # takes, reports it. Left set, a probe failure that the complex
            # acquisition then survived (None, a 2-D array) returned a
            # constructed object with an exception set: SystemError. Past the
            # probe, a dispatched array is acquired exactly as a plain one of
            # its declared type: numpy decides what converts, rank included.
            aapb_lines.append(
                f"    /* dtype dispatch: {real_ect} -> {d_create_fn},"
                f" {act} -> {_create} */\n"
                f"    int _{aname}_real = 0;\n"
                f"    {{\n"
                f"        PyArrayObject *_{aname}_probe ="
                f" (PyArrayObject *)PyArray_CheckFromAny(\n"
                f"            {aname}_obj, NULL, 1, 1,"
                f" NPY_ARRAY_C_CONTIGUOUS, NULL);\n"
                f"        if (_{aname}_probe) {{\n"
                f"            _{aname}_real ="
                f" PyArray_TYPE(_{aname}_probe) == {real_npy};\n"
                f"            Py_DECREF(_{aname}_probe);\n"
                f"        }} else {{\n"
                f"            PyErr_Clear();\n"
                f"        }}\n"
                f"    }}\n"
                f"    PyArrayObject *{aname}_arr = _{aname}_real\n"
                f"        ? {_coerce.array_arg(f'{aname}_obj', real_npy, 'NPY_ARRAY_C_CONTIGUOUS', aname, _hints.get(aname, ''))}\n"
                f"        : {_coerce.array_arg(f'{aname}_obj', anpy, 'NPY_ARRAY_C_CONTIGUOUS', aname, _hints.get(aname, ''))};\n"
                f"    if (!{aname}_arr) {{{cleanup} return -1; }}\n"
                + _rank_guard(aname, cleanup)
                + _coerce.array_len_c(aname, f"{aname}_arr", _eps[aname])
                + "\n"
            )
            allocated.append(aname)
        elif andim == 2:
            aapb_lines.append(
                f"    PyArrayObject *{aname}_arr ="
                f"\n        {_coerce.array_arg(f'{aname}_obj', anpy, 'NPY_ARRAY_C_CONTIGUOUS', aname, _hints.get(aname, ''))};\n"
                f"    if (!{aname}_arr) {{{cleanup} return -1; }}\n"
                # gh-2537: the type's own 2-D guard, or the 1-or-2 a
                # `rank = [1, 2]` declares, through the one emitter.
                + _rank_guard(aname, cleanup, implied=2)
                + _coerce.array_extents_c(
                    aname, f"{aname}_arr", _ranks.get(aname)
                )
            )
            allocated.append(aname)
        else:
            # gh-2004: the rank guard between the acquisition and the
            # length, as a method's array has it -- `PyArray_SIZE` of a 2-D
            # array is a valid-looking length for a 1-D contract.
            aapb_lines.append(
                f"    PyArrayObject *{aname}_arr ="
                f"\n        {_coerce.array_arg(f'{aname}_obj', anpy, 'NPY_ARRAY_C_CONTIGUOUS', aname, _hints.get(aname, ''))};\n"
                f"    if (!{aname}_arr) {{{cleanup} return -1; }}\n"
                + _rank_guard(aname, cleanup)
                + _coerce.array_len_c(aname, f"{aname}_arr", _eps[aname])
                + "\n"
            )
            allocated.append(aname)

    def _omittable_acq(aname: str, andim: int, anpy: str, cleanup: str) -> str:
        """Acquire an array the caller may leave out.

        *aname*'s ``_arr`` starts NULL and its length (or, 2-D, both
        extents: gh-2945) 0, and is only converted when the caller passed
        an array with elements. The one acquisition for both kinds of
        omittable array, a defaulted one and an ``optional`` dispatch one,
        so an empty input is an absent one on both (gh-2951).
        """
        if andim == 2:
            unset = (
                f"    size_t {aname}_dim0 = 0;\n    size_t {aname}_dim1 = 0;\n"
            )
            guard = _rank_guard(aname, cleanup, implied=2)
            measure = _coerce.array_extents_c(
                aname,
                f"{aname}_arr",
                _ranks.get(aname),
                declare=False,
            )
        else:
            unset = f"    size_t {aname}_len = 0;\n"
            guard = _rank_guard(aname, cleanup)
            count = _coerce.array_count_c(f"{aname}_arr", _eps[aname])
            measure = f"    {aname}_len = {count};\n"
        return (
            f"    PyArrayObject *{aname}_arr = NULL;\n"
            + unset
            + f"    if ({_coerce.array_given_c(f'{aname}_obj')}) {{\n"
            f"        {aname}_arr =\n"
            f"            {_coerce.array_arg(f'{aname}_obj', anpy, 'NPY_ARRAY_C_CONTIGUOUS', aname, _hints.get(aname, ''))};\n"
            f"        if (!{aname}_arr) {{{cleanup} return -1; }}\n"
            # gh-2945: an empty input is an omitted one, whatever its rank.
            + _coerce.unless_empty_c(
                f"{aname}_arr",
                f"Py_DECREF({aname}_arr);\n            {aname}_arr = NULL;",
                guard + measure,
            )
            + "\n    }\n"
        )

    # gh-611: a defaulted array always feeds the same create() call
    # (create_call_args, via the ternary-guarded call_parts entry
    # `_array_parts` emits), never an alternate create_fn.
    for aname, _, andim, anpy in def_arr_ip:
        aapb_lines.append(_omittable_acq(aname, andim, anpy, _held()))
        maybe_allocated.append(aname)

    scalar_call_str = create_call_args
    # gh-2004: every array held when an optional one is acquired, which its
    # rank guard releases on top of the optional array itself.
    _opt_cleanup = _held()
    for oname, _, ondim, onpy, oalt_fn in opt_arr_ip:
        # gh-2951: the constructor is chosen by whether there is an array,
        # after the empty one has been dropped.
        aapb_lines.append(
            _omittable_acq(oname, ondim, onpy, _opt_cleanup)
            + f"    if ({oname}_arr) {{\n"
            # gh-1827: the argument list its scaffolded prototype is built
            # from, so the call and the declaration are one list.
            f"        self->handle = {oalt_fn}({alt_ctors[oalt_fn][3]});\n"
            f"        Py_DECREF({oname}_arr);\n"
            f"    }} else {{\n"
            f"        self->handle = {_create}({scalar_call_str});\n"
            f"    }}\n"
        )

    array_args_parse_block = "".join(aapb_lines)
    array_args_decref = "".join(
        f"    Py_DECREF({name}_arr);\n" for name in allocated
    ) + "".join(f"    Py_XDECREF({name}_arr);\n" for name in maybe_allocated)

    if opt_arr_ip:
        create_line = ""
    elif dispatch_meta:
        # gh-1825: the dispatched call, after EVERY array's locals -- the
        # acquisition above only sets `_<name>_real`. Both arguments lists
        # come from the same parts (`alt_ctors`), so they differ only in the
        # dispatched array's element type.
        (_dname,) = dispatch_meta
        _rfn = dispatch_meta[_dname][2]
        create_line = (
            f"    if (_{_dname}_real)\n"
            f"        self->handle = {_rfn}({alt_ctors[_rfn][3]});\n"
            f"    else\n"
            f"        self->handle = {_create}({create_call_args});\n"
        )
    else:
        create_line = f"    self->handle = {_create}({create_call_args});\n"
        # gh-515/gh-219: release the path borrow only AFTER create() has copied
        # the string — dropping it earlier is a use-after-free.
        create_line += "".join(
            f"    {_coerce.path_release(n)}\n" for n in path_ip
        )

    # ── pyi / test helpers ────────────────────────────────────────────────

    _NP_PY_TYPE: dict[str, str] = {
        "float32": "np.float32",
        "float64": "np.float64",
        "complex64": "np.complex64",
        "complex128": "np.complex128",
        "int8": "np.int8",
        "int16": "np.int16",
        "int32": "np.int32",
        "int64": "np.int64",
        "uint8": "np.uint8",
        "uint16": "np.uint16",
        "uint32": "np.uint32",
        "uint64": "np.uint64",
        "uintp": "np.uintp",
        "intp": "np.intp",
    }

    # gh-422: required entries precede every defaulted parameter (Python
    # signatures forbid a default-less arg after a defaulted one — gh-266),
    # but within each group, arrays / string-enums / scalars interleave in
    # TOML declaration order rather than a fixed type-based sequence.
    # gh-1724: every array argument -- `--array-arg`, required, defaulted,
    # optional dispatch -- is annotated by `T.array_param_annotation`, the one
    # spelling the module-aggregated peer (`_stubs._obj_stub`) calls too. This
    # wrote `npt.ArrayLike`, which stated no element type while the module
    # peer said `NDArray[...]` for the same object.
    _any_arr_meta = {
        **_arr_meta,
        **_def_arr_meta,
        **{n: (act, andim) for n, act, andim, *_ in opt_arr_ip},
    }

    def _arr_ann(name: str) -> str:
        act, andim = _any_arr_meta[name]
        real = dispatch_meta.get(name, ("",))[0]
        return T.array_param_annotation(
            act + "[]" * andim, also=real + "[]" if real else ""
        )

    pyi_parts: list[str] = [
        f"{name}: {T.array_param_annotation(ct + '[]')}"
        for (name, _), (ct, __) in zip(_aa, _aa_ctypes)
    ]
    for kind, name in required_entries:
        if kind == "arr":
            pyi_parts.append(f"{name}: {_arr_ann(name)}")
        elif kind == "path":
            # gh-515: required, hence no `= ...` default.
            # gh-623: `str | os.PathLike` — the same annotation the module
            # generator and the class docstring already use, from the one
            # constant beside the coercion that makes it true.
            pyi_parts.append(f"{name}: {_coerce.PATH_PY_TYPE}")
        elif kind == "bytes":
            # gh-565: an opaque blob; required, hence no `= ...` default.
            pyi_parts.append(f"{name}: bytes")
        elif kind == "capsule":
            # gh-790: `object`, not `Any` — the binding accepts the capsule
            # OR anything exposing `._capsule`, and neither is nameable as a
            # type. `object` says "some Python object" and still rejects the
            # int a reader might otherwise try; `Any` would type-check
            # everything, including the mistake.
            #
            # gh-805 §H: `| None` when the handle is nullable, so the stub
            # says what the binding now accepts. No `= None` with it — the
            # argument is still required to be *passed*; being omittable is
            # the separate optionality axis, and advertising a default the
            # binding does not honour is the gh-611 failure this repo already
            # has a checker for.
            # gh-1224: an `object` reference resolves to a real class, so
            # the stub can name it instead of falling back to `object`. The
            # nullability rule above is unchanged -- only the base annotation
            # is better informed.
            _base = _capsule_meta[name][3] or "object"
            _ann = f"{_base} | None" if _capsule_meta[name][2] else _base
            pyi_parts.append(f"{name}: {_ann}")
        elif kind == "str_enum":
            # gh-2743: no default, so required -- no `= ...`, which said
            # the call could omit an argument the binding refuses without.
            choices, _ = _str_enum_by_name[name]
            pyi_parts.append(f"{name}: {T.enum_literal(choices)}")
        else:
            ct = _req_scalar_meta[name][0]
            pyi_parts.append(f"{name}: {scalar_py_annotation(ct)}")
    for kind, name in optional_entries:
        if kind == "str_enum":
            # gh-2736: `Literal[...]` of the choices, the module peer's
            # (`_stubs._py`) spelling -- this said `str` (gh-1905). Only a
            # defaulted one is optional (gh-2743), so it has its default.
            choices, sdflt = _str_enum_by_name[name]
            pyi_parts.append(f'{name}: {T.enum_literal(choices)} = "{sdflt}"')
        elif kind == "opt_arr":
            pyi_parts.append(
                f"{name}: {_arr_ann(name)}{T.OMITTABLE_ARRAY_SUFFIX}"
            )
        elif kind == "def_arr":
            # gh-611: omitted or None, it reaches create() as NULL, so the
            # stub says None is a value (gh-2945), as opt_arr's does.
            pyi_parts.append(
                f"{name}: {_arr_ann(name)}{T.OMITTABLE_ARRAY_SUFFIX}"
            )
        elif kind == "capsule":
            # gh-3159: `...`, not `None` -- they are two different calls.
            _base = _capsule_meta[name][3] or "object"
            pyi_parts.append(f"{name}: {_base} | None = ...")
        else:
            ct, dflt, _dr = _opt_scalar_meta[name]
            # gh-1099: `default_raw` is C jm cannot evaluate, so the stub says
            # `...` rather than inventing a literal. `_dr` was already in scope
            # here and discarded.
            # gh-1271: `str | None` when the parameter declared NULL, from
            # the same predicate `param_fmt` reads to emit `z`. Without this
            # the stub said `tag: str = None`, which is the binding's own
            # behaviour annotated as a type error.
            pyi_parts.append(
                f"{name}: "
                f"{T.py_param_annotation(scalar_py_annotation(ct), ct, dflt or '')}"
                f" = {'...' if _dr and not dflt else _py_default(ct, dflt)}"
            )
    init_params_pyi = ", ".join(pyi_parts)

    pyi_doc_sections: list[str] = []
    if _aa:
        pyi_doc_sections.append(
            "\n".join(
                f"    {name} : array-like\n        {dt} coefficients."
                for name, dt in _aa
            )
        )
    if arr_ip:
        pyi_doc_sections.append(
            "\n".join(
                f"    {aname} : array-like"
                f"{', shape (rows, cols)' if andim == 2 else ''}\n"
                f"        {act}"
                f" {'matrix' if andim == 2 else 'array'}."
                for aname, act, andim, _ in arr_ip
            )
        )
    if str_enum_ip:
        pyi_doc_sections.append(
            "\n".join(
                f"    {sname} : str"
                # gh-2743: a required one has no default to name.
                + (f', default "{sdflt}"' if sdflt else "")
                + f"\n        {enum_param_desc(choices)}"
                for sname, choices, sdflt in str_enum_ip
            )
        )
    if opt_arr_ip:
        pyi_doc_sections.append(
            "\n".join(
                f"    {oname} : array-like or None, optional"
                f"{', shape (rows, cols)' if ondim == 2 else ''}\n"
                f"        {oact} array; when supplied"
                f" {oalt_fn} is called instead of the default constructor."
                for oname, oact, ondim, _, oalt_fn in opt_arr_ip
            )
        )
    # Constructor-param description: manifest doc= override, then the create
    # @param, then a generic stub. (Mirrors the .pyi path in _stubs.py.)
    _manifest_doc = {p[0]: (p[9] if len(p) > 9 else "") for p in params}

    def _pdoc(name: str, required: bool) -> str:
        stub = (
            f"{name} constructor parameter (required)."
            if required
            else f"{name} constructor parameter."
        )
        hdr = create_blk.param_desc(name) if create_blk else None
        return _manifest_doc.get(name) or hdr or stub

    # gh-515: paths and required scalars are both default-less required params,
    # so their doc sections sit together; sorting by declaration index keeps
    # the section in TOML order (the gh-422 invariant).
    _req_doc = (
        [
            (
                _order[name],
                f"    {name} : {scalar_py_annotation(ct)}\n"
                f"        {_pdoc(name, True)}",
            )
            for name, ct, *_ in req_scalar_ip
        ]
        + [
            (_order[name], f"    {name} : str\n        {_pdoc(name, True)}")
            for name in path_ip
        ]
        + [
            # gh-565: a bytes blob is a default-less required param, documented
            # alongside the paths and required scalars in TOML order.
            (_order[name], f"    {name} : bytes\n        {_pdoc(name, True)}")
            for name in bytes_ip
        ]
    )
    if _req_doc:
        pyi_doc_sections.append(
            "\n".join(s for _, s in sorted(_req_doc, key=lambda e: e[0]))
        )
    if opt_scalar_ip:
        # gh-515: a param with no default carries no ", default …" clause.
        # numpydoc already reads a bare `name : type` as having no default,
        # whereas the trailing `, default ` jm used to emit was neither
        # readable prose nor a literal anyone could copy into a call.
        # gh-2703: the clause the class docstring's `_stubs` peer writes, so
        # a `default_raw` constant is named here as well.
        pyi_doc_sections.append(
            "\n".join(
                "    "
                + defaulted_ann(
                    f"{name} : {scalar_py_annotation(ct)}",
                    doc_default(
                        {"type": ct, "default": dflt, "default_raw": dr}
                    ),
                )
                + f"\n        {_pdoc(name, False)}"
                for name, ct, dflt, dr in opt_scalar_ip
            )
        )
    pyi_param_docs = "\n".join(pyi_doc_sections) or "    (none)"

    # gh-610: keyword construction, not positional. A positional example
    # call (the bench fixture, the .pyi doctest) rots silently on any
    # kwlist reorder — jm itself moved string_enum params out of a fixed
    # front-hoisted position (gh-422), and every scaffold generated under
    # the old order kept compiling while starting to mean something
    # different. Keywords are immune to that by construction, and read
    # better as documentation of the object besides. The constructor
    # always supports keywords (init_parse_block below is always built
    # from PyArg_ParseTupleAndKeywords), so this is never a runtime
    # regression the way it would be for a positional-only C API.
    py_create_parts: list[str] = []
    for aname, dt in _aa:
        py_create_parts.append(
            f"{aname}=np.zeros(1, dtype={_NP_PY_TYPE.get(dt, 'np.float32')})"
        )
    for aname, act, andim, _ in arr_ip:
        dt = _CTYPE_TO_DTYPE.get(act, "float32")
        npt = _NP_PY_TYPE.get(dt, "np.float32")
        # gh-1999: one SAMPLE, which is `elements_per_sample` elements --
        # the guard refuses any length that is not whole samples.
        py_create_parts.append(
            f"{aname}=np.zeros((1, 1), dtype={npt})"
            if andim == 2
            else f"{aname}=np.zeros({_eps[aname]}, dtype={npt})"
        )
    # Required scalars' seed value is the type's zero (the stub ctor never
    # validates, so the example still builds green) — gh-266.
    for kind, name in required_entries:
        if kind == "scalar":
            ct, dflt, _dr = _req_scalar_meta[name]
            # gh-1105: an `example_value` outranks the type's zero. That zero
            # is the value a validating constructor rejects, which is why the
            # whole suite was skipped rather than run.
            _ex = _example_values.get(name, "")
            py_create_parts.append(
                f"{name}="
                + (_ex or _py_seed(ct, dflt or _seeds.get(name, "")))
            )
        elif kind == "path":
            # gh-515: jm cannot invent a valid filesystem path, so emit the
            # `...` sentinel — _unseedable_required() already marks the whole
            # ctor unseedable, which suppresses the example and skips the
            # generated tests that would otherwise use this string.
            py_create_parts.append(f"{name}=...")
        elif kind == "bytes":
            # gh-565: jm cannot invent a valid opaque blob (an empty buffer is
            # generally rejected by the restore/decode), so emit the same `...`
            # sentinel — _unseedable_required() marks the ctor unseedable.
            py_create_parts.append(f"{name}=...")
        elif kind == "capsule":
            # gh-790: a handle from another module. jm cannot conjure one, so
            # the same `...` sentinel and the same unseedable treatment.
            py_create_parts.append(f"{name}=...")
        elif kind == "str_enum":
            # gh-2743: required, so passed -- the choice the C seed maps
            # (gh-2565), or the author's `example_value` as written.
            py_create_parts.append(
                f"{name}="
                + (
                    _example_values.get(name, "")
                    or f'"{_str_enum_seed(name)}"'
                )
            )
    # gh-2556: a parameter with a default -- `default` or `default_raw` --
    # is LEFT OUT, so the binding applies its own. Restating it was a second
    # spelling of one value that went wrong whenever Python has none: a
    # `default_raw` rendered as `...` (Ellipsis) or the type's zero instead
    # of the NaN / SIZE_MAX the binding uses. An `example_value` (gh-1105) is
    # still passed: it is the author asking for that value, not a
    # restatement. A scalar that declares no default at all keeps its seed
    # (gh-122), as a required one does.
    for kind, name in optional_entries:
        if name in _example_values:
            py_create_parts.append(f"{name}={_example_values[name]}")
        elif kind == "scalar" and not any(_opt_scalar_meta[name][1:]):
            ct = _opt_scalar_meta[name][0]
            py_create_parts.append(
                f"{name}={_py_seed(ct, _seeds.get(name, ''))}"
            )
    py_create_args = ", ".join(py_create_parts)

    c_create_args = ", ".join(seed for _, seed in c_create_parts_ordered)
    test_obj = py_new(f"        obj = {Component}(", py_create_parts)

    return {
        # gh-790: the borrowed-handle owner refs. Deliberately NOT the
        # `extra_buf_*` slots — `make_methods_ctx` runs after this and
        # replaces those wholesale, so an owner field put there would be
        # silently dropped the moment the object also declared a method.
        "capsule_owner_fields": "".join(
            f"    PyObject *_{c[0]}_owner;\n" for c in capsule_ip
        ),
        "capsule_owner_free": "".join(
            f"    Py_XDECREF(self->_{c[0]}_owner);\n" for c in capsule_ip
        ),
        "create_params": create_params,
        "create_param_docs": create_param_docs,
        # gh-1827: the other constructors the binding calls, declared and
        # stubbed beside create() so a scaffold builds untouched.
        "alt_create_decls": alt_create_decls,
        "alt_create_impls": alt_create_impls,
        # gh-2951: and each one's parameter list by name, which a view's
        # scaffold declares and stubs one at a time (`_view.ctors_of`).
        "alt_create_params": {fn: c[0] for fn, c in alt_ctors.items()},
        "init_kwlist": init_kwlist,
        "ctor_names": ctor_names,
        "init_locals": init_locals,
        "init_post_parse": init_post_parse,
        "init_parse_fmt": init_parse_fmt,
        "init_parse_args": init_parse_args,
        "init_parse_block": init_parse_block,
        "array_args_parse_block": array_args_parse_block,
        "array_args_decref": array_args_decref,
        "create_line": create_line,
        "create_call_args": create_call_args,
        "init_params_pyi": init_params_pyi,
        # gh-623: the signature names `os` only when a path init-param
        # put it there — derived from the rendered parts, so a new path
        # shape cannot forget the import.
        "pyi_os_import": (
            "\nimport os" if _coerce.PATH_PY_TYPE in init_params_pyi else ""
        ),
        # gh-1224. Same "derived from the rendered parts" rule as the line
        # above, and for the same reason: an import kept only because a
        # parameter was declared would outlive the annotation that needed it
        # the first time one was refused or renamed. A class that no longer
        # appears in the signature does not get an import.
        "pyi_object_imports": "".join(
            f"\n{imp}"
            for imp in object_imports
            if imp.rsplit(" import ", 1)[-1] in init_params_pyi
        ),
        "pyi_param_docs": pyi_param_docs,
        "py_create_args": py_create_args,
        # gh-2514: the arguments one by one, so every generated Python call
        # that constructs the object is laid out from them (`py_new`), and
        # the statements the test and benchmark templates write.
        "py_create_parts": py_create_parts,
        **py_new_slots(Component, py_create_parts),
        "c_create_args": c_create_args,
        "c_create_seeds": c_create_parts_ordered,
        # gh-181: on this path an empty c_create_args means the object has no
        # init params, i.e. a `create(void)` — so `<comp>_create()` is callable
        # and the bench must declare `obj` (else the unconditional destroy(obj)
        # below references an undeclared variable and the bench fails to build).
        "bench_create_stmt": (
            f"    {csym}_state_t *obj = {_c_render_name}({c_create_args});"
        ),
        # gh-1328: every C face -- the `_core.c` definition, the `_core.h`
        # declaration, the CTest smoke test and the bench -- names the
        # constructor through this ONE slot, so `create_fn` cannot rename the
        # caller (`_ext.c`) without renaming the callee. Defaults to
        # `<comp>_create`, byte-identical for every project without one.
        "create_name": _c_render_name,
        "bench_destroy_stmt": f"    {csym}_destroy(obj);",
        "getter_setter_test_py": (
            test_obj
            + "\n        assert obj is not None  # no auto-state; add yours here"
        ),
        "reset_test_py": (
            test_obj
            + "\n        assert obj is not None  # no auto-state; add yours here"
        ),
    }


# ---------------------------------------------------------------------------
# make_state_ctx
# ---------------------------------------------------------------------------


def _seed_problem(p: "tuple | list") -> str:
    """Why jm cannot confidently seed init-param *p*, or ``""`` if it can.

    gh-1109 split this out of `_unseedable_required`, which returned one list
    for two situations that are not the same question:

    * ``"none"`` — there is **no value at all**. A ``path`` (gh-515) jm cannot
      invent an existing filesystem path for; a ``bytes`` opaque blob (gh-565)
      whose decode rejects an empty buffer; a ``capsule`` handle (gh-790) that
      belongs to another module. These render as the ``...`` sentinel, which
      is not a call anyone could make.
    * ``"zero"`` — there **is** a seed, the type's zero, and a *validating*
      constructor is expected to reject it (gh-273). The call is well-formed;
      whether it succeeds is a fact about C jm has not read.

    A ``path`` is always required regardless of the ``required`` flag, so the
    flag is not consulted for it, and a capsule is recognised by its KEY, not
    its type, since the type is the pointer's own spelling. Arrays are
    excluded — they seed as ``np.zeros`` and are always positional.

    gh-1105: an author-supplied ``example_value`` is exactly the value jm
    could not invent, so it answers the question outright. Checked first.
    """
    if len(p) > 14 and p[14]:
        return ""
    if len(p) > 10 and p[10]:
        # gh-3159: with a `default_raw` the generated call leaves it out.
        return "" if p[3] else "none"
    if str(p[1]) in ("path", "bytes"):
        return "none"
    if (
        len(p) > 8
        and p[8]  # required
        and not (len(p) > 2 and p[2])  # no default
        and not str(p[1]).endswith("[]")  # scalar
    ):
        return "zero"
    return ""


def _unseedable_required(init_params: list) -> list:
    """Names of init-params jm cannot seed a generated construction with.

    Both kinds `_seed_problem` distinguishes, in declaration order (empty when
    the constructor is fully seedable). This is the predicate the *docs* use —
    the ``Examples`` block and the ``.pyi`` — where the distinction does not
    help: a doctest is executable prose with nowhere to put a fallback, so a
    seed that might be rejected is as unusable as no seed at all. Only the
    generated tests, which can attempt a call and degrade, care which it is.
    """
    return [p[0] for p in init_params if _seed_problem(p)]


def _seedless_required(init_params: list) -> list:
    """The subset with no seed value at all — `_seed_problem` == ``"none"``."""
    return [p[0] for p in init_params if _seed_problem(p) == "none"]


def skip_reason(names: str, what: str = "this smoke test") -> str:
    """Why a generated test skips: *names*, required and unseedable.

    The one sentence, for every face that skips over it -- the object's
    pytest (both forms) and the element contract (`_invariants`,
    ``what="these checks"``). Rendered by `_pyfmt.str_assign_lines`, so it
    fits the column target however long *names* is (gh-2563).

    >>> skip_reason("n")
    'required constructor parameter(s) n have no default; seed valid \
arguments to enable this smoke test'
    """
    return (
        f"required constructor parameter(s) {names} have no default; "
        f"seed valid arguments to enable {what}"
    )


def _ctor_seed_slots(
    component: str,
    init_params: list,
    Component: str = "",
    py_create_parts: "list[str] | None" = None,
    *,
    csym: str,
) -> dict:
    """Smoke-test slots that depend on whether the constructor can be seeded.

    A ``required`` scalar init-param with no default (gh-266) has no value jm
    can put in a generated smoke test. For a constructor that *validates* its
    inputs (rejecting the type's zero — sample rate, span, size …), the
    auto-seeded C smoke (``create(0, …)`` → ``CHECK(obj != NULL)``) and the
    pytest construction then fail with the constructor's own error (gh-273). The
    feature is most useful for exactly such params, so jm must not assert a
    construction it cannot validly seed.

    When such a param exists the generated tests *defer* instead of asserting.
    gh-1109 is about **when** they decide to, and the two faces disagreed:

    - ``obj_null_check`` — the C smoke has always been optimistic. It makes the
      zero-seeded call and treats a NULL return as a skip (prints a note and
      returns 0) rather than ``CHECK(obj != NULL)``. If the constructor accepts
      the seed, the rest of the smoke runs and asserts.
    - ``pytest_class_skip`` / ``pytest_module_skip`` — the Python side skipped
      **unconditionally**, at render time, without ever attempting the call.

    That asymmetry was the whole of gh-1109. The suppression was justified as
    jm being conservative about a ``_core.c`` it deliberately never reads — but
    jm *wrote* that ``_core.c``, and its scaffolded ``create()`` ignores the
    parameter and never validates, so on day one the construction works and the
    suite skips anyway. The issue framed the alternative as reading ``_core.c``
    to find out, and rejected it for three good reasons: jm does not read C,
    the generated test files were create-only then so the answer would be
    frozen at scaffold time (the C smoke still is; the Python test has been
    jm's while it carries ``# jm:generated`` since gh-1489), and an inference
    that goes stale trades a skip for a red suite (gh-1088, red on ``main``
    for 14 runs).

    All three objections are about deciding at RENDER time. None of them apply
    to the C smoke, which decides at *runtime* — so that was the option the
    Python side was missing, not one it had considered and rejected. The pytest
    now attempts the seeded construction once and skips only if it raises,
    carrying the constructor's own message. Nothing is inferred, nothing is
    frozen, and an author who adds validation later gets a skip on the next run
    instead of a failure.

    Only for the ``"zero"`` kind. A ``path``/``bytes``/``capsule`` param has no
    seed at all — it renders as the ``...`` sentinel, which is not a call worth
    attempting — so those keep the unconditional skip.

    ``TypeError`` is deliberately NOT caught. A validating constructor raises
    about a *value*; a ``TypeError`` means jm seeded a call its own generated
    signature does not accept, which is a generator bug and must stay loud.

    Without an unseedable param every slot is its historic value, so existing
    output is byte-identical.
    """
    unseed = _unseedable_required(init_params)
    if not unseed:
        return {
            # gh-934: REQUIRE, not CHECK + a bare `return 1`. The old pair
            # left the process with exit 1 and NOTHING printed -- no FAIL
            # line, no summary -- so a create() returning NULL in CI looked
            # like a crash. REQUIRE reports, then returns through the same
            # epilogue every other exit path uses.
            "obj_null_check": "    REQUIRE(obj != NULL);",
            "pytest_class_skip": "",
            "pytest_module_skip": "",
        }
    names = ", ".join(unseed)
    msg = skip_reason(names)
    return {
        "obj_null_check": (
            "    if (!obj) {\n"
            f"        /* {names}: required with no default — a validating\n"
            f"           {csym}_create() may reject the zero-seeded call\n"
            "           above. Pass valid arguments to smoke-test further. */\n"
            f'        printf("test_{component}_core SKIPPED'
            f' ({names} need seeding)\\n");\n'
            "        return 0;\n"
            "    }"
        ),
        **_pytest_skip_slots(
            msg,
            names,
            Component,
            py_create_parts,
            _seedless_required(init_params),
        ),
    }


#: The unittest-style probe. `setUpClass` runs it once per class and records
#: the reason; `setUp` is what actually skips, so an author adding a method
#: gets the same treatment without repeating the try/except.
_PROBE_CLASS = """\
    @classmethod
    def setUpClass(cls):
{reason}{why}        try:
{call}
        except TypeError:
            raise  # a seeded call the signature rejects is a jm bug
        except Exception as exc:
            cls._jm_skip = reason + ": " + str(exc)
        else:
            cls._jm_skip = ""

    def setUp(self):
        if self._jm_skip:
            self.skipTest(self._jm_skip)

"""

#: The pure-pytest form. Module scope, because `pytestmark` is read at
#: collection time and there is no class to hang a fixture on.
_PROBE_MODULE = """\

{reason}
try:
{call}
except TypeError:
    raise  # a seeded call the signature rejects is a jm bug
except Exception as _jm_exc:
    pytestmark = pytest.mark.skip(reason=_jm_reason + ": " + str(_jm_exc))
"""


def _pytest_skip_slots(
    msg: str,
    names: str,
    Component: str,
    py_create_parts: "list[str] | None",
    seedless: list,
) -> dict:
    """The two pytest slots, deciding at runtime wherever that is possible.

    See `_ctor_seed_slots` for why. The unconditional form is kept for the
    cases where there is nothing to attempt: a ``path``/``bytes``/``capsule``
    param (no seed exists at all), a ``...`` anywhere in the rendered call, or
    a caller that supplied no class name — a probe built from a blank is a call
    to nothing, and skipping for the stated reason beats raising a confusing
    one somewhere else.
    """
    # gh-2563: every line held to the column target. The reason -- fixed
    # prose past 79 columns on its own -- is assigned first, in the layout
    # `str_assign_lines` keeps at any width, and the call and the comment
    # wrap through their own `_pyfmt` primitives.
    parts = list(py_create_parts or [])
    if seedless or not Component or "..." in ", ".join(parts):
        return {
            "pytest_class_skip": (
                "    def setUp(self):\n"
                + str_assign_lines("        ", "reason", msg)
                + "\n        self.skipTest(reason)\n\n"
            ),
            # Led by a blank line: the slot follows the import block,
            # which isort (I001) wants set apart from the first statement.
            "pytest_module_skip": (
                "\n"
                + str_assign_lines("", "_jm_reason", msg)
                + "\npytestmark = pytest.mark.skip(reason=_jm_reason)\n"
            ),
        }
    why = "".join(
        f"{wrapped}\n"
        for line in (
            f"{names}: required with no default, so every call below is",
            "seeded with the type's zero. Whether your create() accepts it",
            "is a fact about C, which jm does not read -- so this asks,",
            "rather than assuming either answer. One probe; the suite skips",
            "only if it is rejected. The C smoke beside this file has always",
            "worked this way.",
        )
        for wrapped in reflow_comment(f"        # {line}")
    )
    return {
        "pytest_class_skip": _PROBE_CLASS.format(
            reason=str_assign_lines("        ", "reason", msg) + "\n",
            why=why,
            call=call_lines(f"            {Component}(", parts),
        ),
        "pytest_module_skip": _PROBE_MODULE.format(
            reason=str_assign_lines("", "_jm_reason", msg),
            call=call_lines(f"    {Component}(", parts),
        ),
    }


#: gh-1882: the manifest keys that hand ``<comp>_reset()``'s body to the
#: author. Read by :func:`declared_reset_impl` and nowhere else.
RESET_IMPL_KEYS = ("reset_impl", "reset_impl_file")


def reset_is_authors(
    *, reset_impl: bool, init_params: "list | tuple" = (), no_reset: bool
) -> bool:
    """Whether what ``reset()`` restores is the author's to say (gh-1882).

    The ONE predicate every artefact that claims something about ``reset()``
    asks: the generated C and Python ``test_reset``, the ``.pyi`` "Reset
    restores defaults" doctest, and the runtime class ``__doc__`` beside it.
    jm can assert "reset restores every declared default" only where jm both
    writes the body and knows the post-create state that body must return
    to. Any one of three facts takes that away:

    - *reset_impl* -- a ``reset_impl`` / ``reset_impl_file`` body (or
      ``jm object --impl reset::...``) replaces jm's. Preserving a field is
      what such a body is usually FOR: a delay line keeps its ``length``.
    - *init_params* -- the constructor is the author's (the #69 contract),
      and ``reset()``'s contract is "back to the post-create state", which
      their ``create()`` now defines. Asserting the declared defaults after a
      reset is the same guess gh-1105 refused to make after construction.
    - *no_reset* -- there is no ``reset()`` at all (gh-542).

    Each artefact used to answer for itself -- ``bool(init_params) or
    no_reset`` at six sites, ``bool(init_params)`` alone at two, and the
    tests not at all -- so a ``reset_impl`` that preserved a field shipped a
    red C test, a red ``test_reset`` and a red doctest.

    Parameters
    ----------
    reset_impl : bool
        The object's ``reset()`` body is the author's, not jm's.
    init_params : sequence
        The object's ``init_params``; any at all make ``create()`` theirs.
    no_reset : bool
        The object's ``no_reset`` manifest key.

    Returns
    -------
    bool
        True when no generated artefact may assert what ``reset()`` restores.

    Examples
    --------
    >>> reset_is_authors(reset_impl=False, init_params=(), no_reset=False)
    False
    >>> reset_is_authors(reset_impl=True, init_params=(), no_reset=False)
    True
    >>> reset_is_authors(
    ...     reset_impl=False, init_params=[("n", "int", "0")], no_reset=False
    ... )
    True
    >>> reset_is_authors(reset_impl=False, no_reset=True)
    True
    """
    return bool(reset_impl) or bool(init_params) or bool(no_reset)


#: gh-2959: the manifest keys that hand ``<comp>_create()``'s body to the
#: author. Read by :func:`declared_create_impl` and nowhere else.
CREATE_IMPL_KEYS = ("create_impl", "create_impl_file")


def declared_create_impl(cfg: dict, component: str) -> "dict[str, str]":
    """The ``create_impl`` / ``create_impl_file`` keys *component* declares.

    gh-2959. With either one, jm does not write the constructor's body, so
    no generated artefact may say what a field holds after construction:
    not the class Examples (`_stubs.class_state_vars`), nor the C and Python
    accessor tests (:func:`make_state_ctx`). Returned as written, for the
    replay to carry as it carries :func:`declared_reset_impl`'s.

    Examples
    --------
    >>> declared_create_impl({"d": {"create_impl": "obj->i = 3;"}}, "d")
    {'create_impl': 'obj->i = 3;'}
    >>> declared_create_impl({"d": {}}, "d")
    {}
    """
    section = cfg.get(component, {})
    return {k: section[k] for k in CREATE_IMPL_KEYS if section.get(k)}


def declared_reset_impl(cfg: dict, component: str) -> "dict[str, str]":
    """The ``reset_impl`` / ``reset_impl_file`` keys *component* declares.

    gh-1882. Returned as written, so ``jm apply``'s replay can carry them
    into the scratch manifest it rebuilds (`_apply._object_kwargs`) and every
    render there -- a method's, the module ``.pyi``'s -- reads the same
    answer the real manifest gives.

    Examples
    --------
    >>> declared_reset_impl({"d": {"reset_impl": "state->i = 0;"}}, "d")
    {'reset_impl': 'state->i = 0;'}
    >>> declared_reset_impl({"d": {}}, "d")
    {}
    """
    section = cfg.get(component) or {}
    return {k: section[k] for k in RESET_IMPL_KEYS if section.get(k)}


def manifest_reset_is_authors(
    cfg: dict, component: str, init_params: "list | None" = None
) -> bool:
    """:func:`reset_is_authors` for *component*, read from the manifest.

    *init_params* overrides the component's own -- a view (gh-504) is built
    by its own constructor over its parent's ``reset()``.

    Examples
    --------
    >>> manifest_reset_is_authors({"d": {"reset_impl_file": "x.c::f"}}, "d")
    True
    >>> manifest_reset_is_authors({"d": {}}, "d")
    False
    """
    return reset_is_authors(
        reset_impl=bool(declared_reset_impl(cfg, component)),
        init_params=(
            C.init_params(cfg, component)
            if init_params is None
            else init_params
        ),
        no_reset=C.is_no_reset(cfg, component),
    )


def _reset_call_test_c(csym: str) -> str:
    """The C ``reset`` test that only calls it -- no claim about the result.

    Shared by the no-state object (whose fields are hand-written) and by any
    object whose ``reset()`` is the author's (gh-1882), so the two cannot
    grow different spellings of "call it and assert nothing".

    Examples
    --------
    >>> print(_reset_call_test_c("dl"))
        /* reset */
        dl_reset(obj);
    """
    return f"    /* reset */\n    {csym}_reset(obj);"


# gh-542: every slot that carries part of the reset() surface — the C
# binding, its PyMethodDef row, the sacred _core.h declaration and _core.c
# definition, the .pyi stub, and the generated CTest/pytest that exercise it.
# `no_reset` blanks the lot, so the method is *removed* rather than stubbed:
# a stub returns None and the caller believes the reset happened, which is the
# silent degradation the flag exists to eliminate.
_RESET_SLOTS = (
    "builtin_reset_c",
    "builtin_reset_pmd",
    "builtin_reset_decl",
    "builtin_reset_pyi",
    "reset_assignments",
    "reset_c_open",
    "reset_c_close",
    "reset_test_c",
    "reset_test_py",
    "reset_test_py_pure",
    "reset_test_py_def",
    "reset_test_py_pure_def",
    "lifecycle_reset",
)


def _reset_wrapper_slots(component: str, *, csym: str) -> dict[str, str]:
    """Default text for the slots that *wrap* a reset body (gh-542).

    These were hardcoded in the templates until `no_reset` needed to remove
    the enclosing function/test rather than just empty its body. The values
    below reproduce the previous template text byte for byte, so an object
    without the flag renders identically.

    Parameters
    ----------
    component : str
        Lowercase component id — the C symbol prefix.

    Examples
    --------
    >>> print(_reset_wrapper_slots("acq", csym="acq")["reset_c_open"], end="")
    <BLANKLINE>
    void
    acq_reset(acq_state_t *state)
    {
    """
    return {
        "reset_c_open": (f"\nvoid\n{csym}_reset({csym}_state_t *state)\n{{\n"),
        "reset_c_close": "\n}\n",
        "reset_test_py_def": "\n    def test_reset(self):\n",
        "reset_test_py_pure_def": "\ndef test_reset():\n",
        # The _core.h lifecycle summary. Blanked under `no_reset` so the
        # sacred header does not advertise a verb the API no longer has.
        "lifecycle_reset": " / reset",
    }


def _apply_no_reset(ctx: dict, no_reset: bool) -> dict:
    """Blank every reset slot in *ctx* when *no_reset* is set (gh-542).

    Applied immediately before `make_state_ctx` returns — after every
    conditional `update()` — so no later branch can reintroduce a reset slot
    the manifest asked to have removed.

    Parameters
    ----------
    ctx : dict
        The assembled context; mutated in place.
    no_reset : bool
        The object's ``no_reset`` manifest key.

    Returns
    -------
    dict
        The same *ctx*, for use as a return expression.

    Examples
    --------
    >>> _apply_no_reset({"builtin_reset_pyi": "x"}, False)
    {'builtin_reset_pyi': 'x'}
    >>> _apply_no_reset({"builtin_reset_pyi": "x"}, True)["builtin_reset_pyi"]
    ''
    >>> sorted(_apply_no_reset({}, True).values())
    ['', '', '', '', '', '', '', '', '', '', '', '', '']
    """
    if no_reset:
        for key in _RESET_SLOTS:
            ctx[key] = ""
    return ctx


#: Slots whose text is a DECLARATION in the sacred header, paired with the
#: definition slot that carries the same function's body. Under
#: ``header_only`` the declaration is dropped and the definition moves into
#: the header as ``static inline`` -- see :func:`apply_header_only`.
_HEADER_ONLY_DECL_SLOTS = (
    # gh-1827: its definitions ride in `inline_core` beside create()'s.
    "alt_create_decls",
    "builtin_reset_decl",
    "steps_c_decl",
    "getter_setter_decls",
    "serializable_decls",
)

#: Definition slots, in the order the header should carry them.
_HEADER_ONLY_DEF_SLOTS = (
    "reset_c_open",
    "reset_assignments",
    "reset_c_close",
    "steps_c_impl",
    "getter_setter_impls",
    "serializable_impls",
)


def _header_only_defs(ctx: dict) -> str:
    """Render the definition slots in the layout ``_core.c`` gives them.

    gh-1363. The slots are fragments, not self-delimiting functions: the
    ``_core.c`` template supplies the line breaks between them. Joining them
    bare dropped those breaks, so an accessor's return type landed on the
    closing brace of ``steps()`` -- ``}float`` -- and :func:`staticize`, which
    works line by line, then prefixed the NAME line instead, giving
    ``static inline q_get_scale(`` with the type stranded above it.

    So the layout is read from the template itself -- the lines from the
    first definition slot to the last -- rather than restated here, which
    would be a second copy of it free to drift. Both faces of a component,
    ``_core.c`` and the header-only header, then separate the same slots the
    same way.

    Examples
    --------
    >>> _header_only_defs({"steps_c_impl": "}", "getter_setter_impls": "x"})
    '\\n}\\n\\nx\\n'
    >>> _header_only_defs({"getter_setter_impls": "x"})
    '\\nx\\n'
    >>> _header_only_defs({})
    ''
    """
    from .._render import COMPONENT_CORE_C, render

    first = f"/*<<{_HEADER_ONLY_DEF_SLOTS[0]}>>*/"
    last = f"/*<<{_HEADER_ONLY_DEF_SLOTS[-1]}>>*/"
    start = COMPONENT_CORE_C.index(first)
    end = COMPONENT_CORE_C.index("\n", COMPONENT_CORE_C.index(last)) + 1
    slots = {k: str(ctx.get(k, "")) for k in _HEADER_ONLY_DEF_SLOTS}
    # An empty slot (no_step, no state) leaves its separators behind; in a
    # file the author owns from here on, collapse them so every definition
    # is preceded by exactly one blank line. The header template already
    # puts the line break before its extern "C" close.
    text = render(COMPONENT_CORE_C[start:end], slots).strip("\n")
    return "\n" + re.sub(r"\n{3,}", "\n\n", text) + "\n" if text else ""


def apply_header_only(
    ctx: dict, header_only: bool, family: "object | None" = None
) -> dict:
    """Move the core's definitions into the header as ``static inline``.

    gh-1311, and the peer of :func:`_apply_no_reset` in shape -- but NOT in
    placement, which is the thing to get right. ``_apply_no_reset`` runs
    inside ``make_state_ctx`` because every reset slot is that builder's own.
    This one is not: ``steps_c_decl`` and ``steps_c_impl`` come from
    ``make_step_ctx``, which runs AFTER. Called from there it blanked slots
    that did not exist yet and read a ``component`` the caller had not set,
    so the header kept its ``steps()`` prototype and the inline definitions
    were emitted for ``_state_t *_create`` -- measured, not reasoned.

    So it runs where the FULL context is assembled, immediately before the
    templates are rendered.

    A ``header_only`` component has no ``_core.c`` -- its whole
    implementation is inline in the sacred header -- so an EXTERNAL
    declaration there would be a promise nothing keeps. jm's own scaffold has to link before
    the author has written a line of it ("no foot-guns, all green from day
    one"), which means the generated header carries stub **definitions**, not
    prototypes, and the author replaces them with the real thing.

    ``static inline`` rather than plain ``static``: each translation unit
    including the header gets its own copy, which is what a header-only core
    is for, and an unused ``static inline`` does not warn the way an unused
    ``static`` does.

    The bodies are **not rewritten** here. They are the same slots
    ``_core.c`` renders, so the two faces cannot describe different
    functions -- only where they land differs.

    gh-1679: the definitions land BELOW the inline ``step()``, whose body
    may call any of them, so each keeps a declaration above it -- a
    ``static inline`` prototype (:func:`family_declarations`), which the
    definition further down keeps. A non-static one would be the compile
    error above; a static one is plain C99.

    Examples
    --------
    >>> d = "void q_steps(q_state_t *s);"
    >>> apply_header_only({"csym": "q", "steps_c_decl": d}, False)[
    ...     "steps_c_decl"
    ... ]
    'void q_steps(q_state_t *s);'
    >>> print(apply_header_only({"csym": "q", "steps_c_decl": d}, True)[
    ...     "steps_c_decl"
    ... ], end="")
    static inline void q_steps(q_state_t *s);
    """
    L = chr(10)
    # gh-1591: every name built here is a C symbol, so from the stem.
    csym = str(ctx["csym"])
    # create/destroy are the two the header states literally rather than
    # through a definition slot, so their declaration text is built here and
    # their bodies come from the same slots `_core.c` uses.
    #
    # gh-1328: the NAME comes from `create_name`, never from `comp` -- the
    # header must declare the function `_core.c` defines and `_ext.c` calls,
    # and `create_fn` renames all three at once.
    cname = CSYM.ctx_create_name(ctx)
    ctx["create_decl"] = (
        f"{csym}_state_t *{cname}({ctx.get('create_params', '')});"
    )
    ctx["destroy_decl"] = (
        f"{ctx.get('destroy_c_ret', 'void')} {csym}_destroy"
        f"({csym}_state_t *state);"
    )
    if not header_only:
        ctx.setdefault("inline_core", "")
        return ctx
    if family is not None:
        return _apply_core_family(ctx, family)
    # On its own line, as `_core.c`'s template puts the slot: glued to the
    # `return` that follows, a body was `(void)k;    return obj;`.
    create_body = ctx.get("create_assignments", "")
    lifecycle = (
        f"{L}static inline {csym}_state_t *{L}"
        f"{cname}({ctx.get('create_params', '')}){L}{{{L}"
        f"    {csym}_state_t *obj = calloc(1, sizeof(*obj));{L}"
        f"    if (!obj){L}        return NULL;{L}"
        f"{create_body + L if create_body else ''}"
        f"    return obj;{L}}}"
        # gh-1827: the dispatch / optional-array constructors, where
        # `_core.c` puts them -- right after create().
        f"{staticize(ctx.get('alt_create_impls', ''))}{L}{L}"
        f"static inline {ctx.get('destroy_c_ret', 'void')}{L}"
        f"{csym}_destroy({csym}_state_t *state){L}{{{L}"
        f"{ctx.get('destroy_impl', '')}    free(state);"
        f"{ctx.get('destroy_ret_stmt', '')}{L}}}{L}"
    )
    ctx["inline_core"] = lifecycle + staticize(_header_only_defs(ctx))
    ctx["alt_create_impls"] = ""
    ctx["create_decl"] = ""
    ctx["destroy_decl"] = ""
    # gh-1679: each definition lands in `inline_core`, BELOW the inline
    # step, and the step's body may call any of them -- so each is declared
    # above it as a `static inline` prototype (a non-static one ahead of a
    # `static inline` definition is a compile error; a static one is C99).
    for key in _HEADER_ONLY_DECL_SLOTS:
        ctx[key] = family_declarations(ctx.get(key, ""))
    for key in _HEADER_ONLY_DEF_SLOTS:
        ctx[key] = ""
    return ctx


#: Every slot that states a function in the header of a macro-family member:
#: the declarations a plain component carries, plus ``step()``'s inline
#: definition, which the family macro supplies instead.
_FAMILY_DECL_SLOTS = (
    "create_decl",
    "destroy_decl",
    *_HEADER_ONLY_DECL_SLOTS,
    "step_impl_def",
    "property_decls",
    "method_decls",
)

#: A prototype, possibly spread over several lines: it starts at column 0
#: and runs to the first ``;`` without crossing a brace or a comment.
_PROTOTYPE_RE = re.compile(r"^[A-Za-z_][^;{}/]*\([^;{}]*\);", re.MULTILINE)


def family_declarations(text: str) -> str:
    r"""Every function *text* states, as a one-line ``static inline`` prototype.

    gh-1310. A macro-family member's header holds no definitions -- the
    family macro supplies every one -- so each definition jm would have
    written loses its body, and each prototype becomes ``static inline`` to
    match the definition it now declares (a non-static declaration ahead of a
    ``static inline`` definition is a compile error). Doc comments are kept:
    they document the declaration, which is what Doxygen and `_docsync` read.

    One line each, because `apply` refreshes prototypes by reading them back
    one line at a time (`_init._core_h_decl_lines`); a prototype spread over
    several lines would be frozen at whatever the scaffold first wrote.

    Examples
    --------
    >>> print(family_declarations(
    ...     "/** doc */\nstatic inline int\nq_step(const q_state_t *s, float x)"
    ...     "\n{\n    return (int)x;\n}\n"
    ...     "void q_reset(q_state_t *s);\n"
    ... ))
    /** doc */
    static inline int q_step(const q_state_t *s, float x);
    static inline void q_reset(q_state_t *s);
    <BLANKLINE>
    """
    from .._init import _function_bodies_blanked

    # Bodies first, on the comment-aware mask, so a brace inside a comment or
    # string cannot end one early; then `) {  }` collapses to `);`.
    text = re.sub(r"\)\s*\{\s*\}", ");", _function_bodies_blanked(text))

    def one_line(m: "re.Match[str]") -> str:
        proto = " ".join(m.group(0).split())
        proto = proto.replace("( ", "(").replace(" )", ")")
        return (
            proto if proto.startswith("static") else "static inline " + proto
        )

    return _PROTOTYPE_RE.sub(one_line, text)


def _apply_core_family(ctx: dict, family) -> dict:
    """The header of a ``header_only`` core whose definitions come from a
    family macro (gh-1310): declarations, then one invocation line.

    Unlike plain ``header_only``, jm writes NO body here -- not the lifecycle
    and not an accessor -- because each would be a second definition of a
    function the macro already defines. The declaration slots stay where a
    plain component has them, so each keeps the doc comment the template
    puts above it.

    The family header's ``#include`` is not emitted here: `C.param_headers`
    carries it, so it arrives through the same include slot, and the same
    `apply` injection, as every other header the component needs.
    """
    for key in _FAMILY_DECL_SLOTS:
        ctx[key] = family_declarations(str(ctx.get(key, "")))
    for key in _HEADER_ONLY_DEF_SLOTS:
        ctx[key] = ""
    ctx["inline_core"] = f"\n{family.invocation}\n\n"
    return ctx


def staticize(text: str) -> str:
    r"""Prefix every top-level C definition in *text* with ``static inline``.

    A definition starts at column 0 with an identifier and opens a
    parameter list either on that line (``void ring_steps(``) or on the
    next (``void`` / ``ring_reset(...)``). Both spellings are emitted by
    jm's own slots, and handling only the second left ``steps()`` with
    external linkage in every translation unit that included the header --
    measured, not reasoned.

    Anything already ``static`` is left alone, so this is idempotent.

    Examples
    --------
    >>> staticize("void f(int x)\n").strip()
    'static inline void f(int x)'
    >>> staticize("void\nf(int x)\n").splitlines()[0]
    'static inline void'
    >>> staticize("static inline void f(void) { }\n")
    'static inline void f(void) { }\n'
    """
    out, lines = [], text.splitlines(keepends=True)
    # The two-line spelling puts the return type and the name on separate
    # lines, and BOTH look like the start of a definition. Prefixing each
    # gives `static inline void` / `static inline f(...)` -- 'duplicate
    # static', a compile error. One prefix per definition.
    consumed = False
    for n, line in enumerate(lines):
        if consumed:
            consumed = False
            out.append(line)
            continue
        if not line[:1].isalpha() or line.startswith("static"):
            out.append(line)
            continue
        nxt = lines[n + 1] if n + 1 < len(lines) else ""
        if "(" in line:
            out.append("static inline " + line)
        elif nxt[:1].isalpha() and "(" in nxt:
            out.append("static inline " + line)
            consumed = True
        else:
            out.append(line)
    return "".join(out)


def _state_struct_decl(
    component: str,
    Component: str,
    fields: str,
    opaque: bool = False,
    create_name: str = "",
    *,
    csym: str,
) -> str:
    """The state struct as the PUBLIC header declares it.

    Default: the complete type jm has always emitted, byte-identical — the
    ``property_struct_fields`` token stays nested so `make_properties_ctx`,
    which runs later, still lands its fields inside the braces.

    gh-588 ``opaque_state``: a forward declaration instead, leaving the
    definition to hand-written ``_core.c``. Otherwise an object's struct is
    *always* published in full, so adopting the object kind for a resource-ish
    component — doppler's reader holds a ``FILE *``, a scratch buffer and a
    decoded-keyword array — means exporting all of it as API. The handle kind
    never had that problem, and the divergence is what #525 called out.

    Mechanically the binding only ever handles the state through a pointer
    (``self->handle``; create/destroy/reset all take one), so an incomplete
    type is fine. The blocker is the ``static inline <comp>_step()`` that lives
    in this header and dereferences state — hence ``opaque_state`` requires
    ``no_step``, which `_object` validates rather than leaving to the compiler.
    """
    # gh-1328: the doc comment names the constructor the author actually
    # calls. Naming `<comp>_create()` under a `create_fn` project points the
    # reader at a function the tree does not contain.
    _cn = CSYM.create_name(csym, create_name)
    if opaque:
        return (
            f"/**\n"
            f" * @brief {Component} state (opaque).\n"
            f" *\n"
            f" * The definition lives in {component}_core.c; this header\n"
            f" * exports only the handle type. Allocate with\n"
            f" * {_cn}().\n"
            f" */\n"
            f"typedef struct {csym}_state {csym}_state_t;"
        )
    return (
        f"/**\n"
        f" * @brief {Component} state.\n"
        f" *\n"
        f" * Allocate with {_cn}().\n"
        f" */\n"
        f"typedef struct {{\n"
        f"{fields}/*<<property_struct_fields>>*/\n"
        f"}} {csym}_state_t;"
    )


def _state_struct_def(csym: str, fields: str, opaque: bool) -> str:
    """The state struct's *definition*, for ``_core.c`` (gh-588).

    Empty unless ``opaque_state`` — and empty renders as the blank line that
    already sat between the include and the first function, so a non-opaque
    ``_core.c`` is byte-identical.

    Under ``opaque_state`` the header carries only
    ``typedef struct <c>_state <c>_state_t;``, so the definition has to be
    ``struct <c>_state { … };`` here — a named struct, not the anonymous one
    the public form uses.
    """
    if not opaque:
        return ""
    return f"\nstruct {csym}_state {{\n{fields}}};\n"


def _reset_docs(
    component: str,
    doc_blocks: "dict | None",
    *,
    csym: str,
) -> "tuple[str, str]":
    """``(runtime_c_literal, pyi_body)`` for the built-in ``reset()``.

    The header is the single source of truth for documentation, and ``reset``
    was one of the built-ins that never consulted it: a hand-written ``@brief``
    on ``<comp>_reset`` reached the module ``.pyi`` and nothing else, so the
    same header documented the method on one face and not the other (gh-676/
    gh-644).

    gh-700: the runtime half then stopped at the ``@brief`` while the stub got
    the whole block, so an authored extended description or ``@code`` showed up
    in the stub and not in ``help()``. Both now render from the one parsed
    block through the shared builders, so they differ only by indent and
    delimiters.

    The first element is a **finished C string literal**, escaped by
    ``_build_ml_doc`` — it used to be raw text interpolated into ``"{...}"`` by
    both call sites, so a ``@brief`` containing a quote emitted a module that
    did not compile (gh-633's class, the same one gh-643 found on module free
    functions).

    An absent or scaffold-template block (filtered upstream by
    ``_object._load_doc_blocks``) yields the canned text, which is what keeps a
    fresh scaffold idempotent.
    """
    blk = (doc_blocks or {}).get(f"{csym}_reset")
    canned = "Reset state to post-create defaults."
    if blk is None or not blk.brief:
        return _build_ml_doc([canned]), (
            "        " + docstring_literal(canned) + "\n"
        )
    pyi = "\n".join(render_numpy_doc(blk, "reset", [], "None")) + "\n"
    rt = _build_ml_doc(render_runtime_doc(blk, "reset", [], "None"))
    return rt, pyi


def _ctor_c_type(pname: str, declared: str, rendered: str) -> str:
    """The C type to DECLARE *pname* with, honouring gh-1096's ``c_type``.

    jm's type vocabulary has no enum typedef. A ``string_enum:``/``enum:``
    init-param therefore renders ``int`` in the injected ``create()``, and an
    author whose C really does take ``det_noise_mode_t`` had no way to say so
    — gh-1076's CTOR check then reported the disagreement forever, and
    ``jm apply`` *rewrote the header down to ``int``* to match the manifest,
    silently weakening a public C API to satisfy a comparison.

    This changes the declaration and **nothing else**. The binding still parses
    a choice string, still validates it to an index, and still passes an
    ``int``; C converts it to the enum at the call, which is why the two were
    interchangeable in the first place and why doppler's bindings were correct
    the whole time.

    That interchangeability is also the limit, so it is enforced rather than
    documented: the override is accepted only where jm renders an **integer**
    parameter. Allowing it anywhere would let a manifest declare ``float`` over
    a parameter jm passes an ``int`` to — a silent ABI mismatch that compiles.

    Parameters
    ----------
    pname : str
        The parameter name, for the refusal message.
    declared : str
        The manifest's ``c_type``, or ``""`` when absent.
    rendered : str
        The C type jm would emit on its own.

    Returns
    -------
    str
        *declared* when it is set and legal, else *rendered*.

    Raises
    ------
    ValueError
        When ``c_type`` is set on a parameter jm does not render as an integer.

    Examples
    --------
    >>> _ctor_c_type("noise_mode", "det_noise_mode_t", "int")
    'det_noise_mode_t'
    >>> _ctor_c_type("noise_mode", "", "int")
    'int'
    >>> _ctor_c_type("gain", "my_gain_t", "double")
    Traceback (most recent call last):
        ...
    ValueError: init_param 'gain': `c_type` is only for a parameter jm declares as an integer, and this one is `double`. jm passes an int and lets C convert, which is what makes the override safe; over a `double` it would be a silent ABI mismatch that still compiles.
    """
    if not declared:
        return rendered
    if _CTYPE_META.get(rendered, {}).get("kind") != "int":
        raise ValueError(
            f"init_param '{pname}': `c_type` is only for a parameter jm"
            f" declares as an integer, and this one is `{rendered}`. jm"
            " passes an int and lets C convert, which is what makes the"
            " override safe; over a `double` it would be a silent ABI"
            " mismatch that still compiles."
        )
    return declared


def _ctor_extent_names(pname: str, derived, ndim: int) -> "list[str]":
    """The names a 2-D array init-param's two extents are DECLARED with.

    gh-1097. jm already models a 2-D array init-param completely: it declares
    ``(const T *ref, size_t ref_dim0, size_t ref_dim1)``, the binding requires
    ``PyArray_NDIM == 2``, and it passes both dimensions. The only thing
    missing was a way to *name* the extents, so a C API taking ``(ref, ny,
    nx)`` — doppler's ``corr2d_create`` — could not be described and CTOR
    reported it forever.

    So this is the 2-D sibling of gh-900's ``derived``, and deliberately the
    same key: that one already means "the extent is a named parameter, not the
    trailing ``<name>_len``". A string names one extent, a list names several.
    Unlike the 1-D case nothing moves — jm already puts a 2-D array's extents
    after the pointer, which is where the C APIs seen so far put them — so
    this renames and nothing more.

    Returns
    -------
    list of str
        The declared extent names, defaulting to ``<name>_dim0`` … when
        *derived* is absent.

    Raises
    ------
    Refusal
        When the list's length does not match the array's rank. A ``derived``
        naming one extent of a 2-D array would silently drop the other from
        the declaration while the binding still passed it.

    Examples
    --------
    >>> _ctor_extent_names("ref", ["ny", "nx"], 2)
    ['ny', 'nx']
    >>> _ctor_extent_names("ref", "", 2)
    ['ref_dim0', 'ref_dim1']
    >>> _ctor_extent_names("code", ["nx"], 1)
    ['nx']
    >>> _ctor_extent_names("ref", ["ny"], 2)
    Traceback (most recent call last):
        ...
    just_makeit._report.Refusal: init_param 'ref': `derived` names 1 extent but the array is 2-D. Name every extent, in the order create() takes them.
    """
    if isinstance(derived, str):
        derived = [derived] if derived else []
    names = list(derived or [])
    if not names:
        return [f"{pname}_dim{i}" for i in range(ndim)]
    if len(names) != ndim:
        raise Refusal(
            f"init_param '{pname}': `derived` names {len(names)} extent"
            f"{'' if len(names) == 1 else 's'} but the array is {ndim}-D."
            " Name every extent, in the order create() takes them."
        )
    return names


def make_state_ctx(
    component: str,
    Component: str,
    state_vars: list[tuple[str, str, str]],
    array_args: list[tuple[str, str]] = (),
    no_state: bool = False,
    init_params: list[tuple] = (),
    init_post_parse_impl: str = "",
    opaque_fields: list[tuple[str, str]] = (),
    no_ctor_names: "frozenset[str]" = frozenset(),
    create_fn: "str | None" = None,
    no_reset: bool = False,
    header_only: bool = False,
    opaque_state: bool = False,
    doc_blocks: dict | None = None,
    *,
    csym: str,
    str_hints: "dict[str, str] | None" = None,
    reset_impl: bool = False,
    create_why: bool = False,
    create_impl: bool = False,
) -> dict[str, str]:
    """Return template context keys derived from the state variable list.

    *csym* is the component's C symbol stem (``_csym.stem``, gh-1591): every
    identifier built here -- ``<stem>_create``, ``<stem>_state_t``, the
    accessors -- derives from it, while *component* stays the FILE stem.
    Keyword-only and required, so a caller cannot fall back to the name.

    Each entry in state_vars is (name, ctype, default), where default is a
    C literal used for both reset and as the Python __init__ default value.
    Array types like 'float[64]' are always zero-initialised and do not
    appear as constructor parameters.

    array_args is a list of (name, dtype) pairs from --array-arg, e.g.
    [("h", "float32")].  Each becomes a required positional constructor
    argument: const <ctype> *name, size_t name_len.  Array args appear
    before scalar args in both the kwlist and the create() signature.

    create_fn overrides the C constructor the generated ``tp_init`` calls.
    Default None ⇒ ``<component>_create`` (today's behaviour, byte-identical
    output for every existing caller).  A view (gh-504) passes its own
    constructor (e.g. ``acq_create_burst``) so a second class over the same
    core builds from a different constructor.  Only the ``create_line`` slot
    honours it; the per-array-arg dtype/optional-array dispatch paths embed
    ``<component>_create`` directly and blank ``create_line``, so callers that
    use those paths must not also pass ``create_fn`` (the view generator
    rejects array-dispatch parents up front).

    create_why (gh-2552) appends ``const char **why`` to every constructor
    the binding calls, LAST, and passes the address of a ``_why`` local
    initialised to NULL; `make_errors_ctx` raises what it holds. It is the
    C side only -- Python never sees the parameter.

    str_hints maps an array state field to its ``str_hint`` (gh-1761),
    from `_config.state_str_hints`: its ``set_<name>`` appends it to the
    refusal of a ``str``. A field absent from it -- every field, when the
    caller passes none -- keeps the plain ``jm_array_arg`` call.

    no_reset removes the reset() surface entirely (gh-542) — binding, C
    declaration and definition, .pyi entry, and the generated tests that
    call it.  For an object with nothing coherent to reset, a generated
    no-op would report success for work that never happened; removing the
    method makes the absence explicit instead.

    reset_impl says the object's reset() body is the author's (a
    ``reset_impl`` / ``reset_impl_file`` key, or ``--impl reset::...``).
    With *init_params* and *no_reset* it is an input to
    :func:`reset_is_authors` (gh-1882): when that holds, the generated C and
    Python reset tests only call reset() rather than assert the declared
    defaults it may deliberately not restore.

    create_impl says the constructor's body is the author's (a
    ``create_impl`` / ``create_impl_file`` key, gh-2959), so the accessor
    tests assert no field's value after construction.
    """
    _create = CSYM.create_name(csym, create_fn)
    # gh-1882: one answer for both reset tests below and every docstring
    # that demonstrates reset().
    _authors_reset = reset_is_authors(
        reset_impl=reset_impl, init_params=init_params, no_reset=no_reset
    )
    # gh-676/gh-644: one lookup, both faces, both branches below.
    _reset_rt, _reset_pyi = _reset_docs(component, doc_blocks, csym=csym)
    if no_state:
        _ns_reset_fn = f"{Component}Obj_reset"
        base = {
            "ComponentW": f"{Component}Obj",
            "state_struct_fields": "    /* <<IMPLEMENT: add fields >> */",
            "create_params": "void",
            # gh-1328: `create_name` travels WITH `create_params` -- the two
            # halves of the same prototype, and the C templates carry a slot
            # for each. A branch that sets one and not the other writes a
            # file with an unfilled `<<create_name>>`, which `_init` refuses
            # rather than emits. That refusal is how this branch was found.
            "create_name": _create,
            "create_param_docs": (
                " * @param (none)  Caller is responsible for all state management."
            ),
            "alt_create_decls": "",  # gh-1827
            "alt_create_impls": "",
            "getter_setter_decls": "",
            "create_assignments": "    /* <<IMPLEMENT: initialise state >> */",
            # gh-1857: `state` waits for the author like every other
            # parameter of a stub, and says so rather than warn.
            "reset_assignments": (
                "    /* <<IMPLEMENT: restore defaults >> */\n    (void)state;"
            ),
            "destroy_impl": "    /* <<IMPLEMENT: free resources >> */\n",
            "getter_setter_impls": "",
            "init_kwlist": "NULL",
            "ctor_names": [],
            "init_locals": "",
            "init_post_parse": "",
            "init_parse_fmt": "|",
            "init_parse_args": "",
            "init_parse_block": "    (void)args;\n    (void)kwds;\n",
            "create_call_args": "",
            # gh-1021: emitted by make_enum_tables_ctx when any method
            # parameter or property references an [[enum]]; empty here
            # so a type without one renders exactly as before.
            "enum_tables": "",
            "getter_setter_methods_c": "",
            "getter_setter_pymethoddef": "",
            "init_params_pyi": "",
            "pyi_os_import": "",
            "pyi_any_typing": "",
            "pyi_object_imports": "",
            "pyi_param_docs": "    (none)",
            "getter_setter_stubs_pyi": "",
            "py_create_args": "",
            "py_create_parts": [],
            **py_new_slots(Component, []),
            "getter_setter_test_py": (
                "        pass  # no auto-state; add assertions for your fields"
            ),
            "reset_test_py": (
                "        pass  # no auto-state; add assertions for your reset"
            ),
            "getter_setter_test_py_pure": (
                "    pass  # no auto-state; add assertions for your fields"
            ),
            "reset_test_py_pure": (
                "    pass  # no auto-state; add assertions for your reset"
            ),
            "c_create_args": "",
            "c_create_seeds": [],
            # gh-1742: a no-state object's constructor is `create(void)` --
            # `create_params` above -- so it is callable, exactly as gh-181
            # found for a no_step one. A TODO comment in its place declared
            # `obj` only inside the comment, and any method the bench then
            # timed passed an undeclared `obj`: the tree did not build.
            "bench_create_stmt": (f"    {csym}_state_t *obj = {_create}();"),
            "bench_destroy_stmt": f"    {csym}_destroy(obj);",
            "getter_setter_test_c": "",
            "reset_test_c": _reset_call_test_c(csym),
            "array_args_parse_block": "",
            "array_args_decref": "",
            "create_line": (f"    self->handle = {_create}();\n"),
            "method_decls": "",
            "capsule_owner_fields": "",  # gh-790
            "capsule_owner_free": "",
            "extra_buf_fields": "",
            "extra_buf_free": "",
            "extra_buf_alloc": "",
            "extra_methods_c": "",
            "extra_methods_pymethoddef": "",
            "getset_def": "",
            "tp_getset_decl": "",
            "property_decls": "",
            "property_struct_fields": "",
            "builtin_reset_c": (
                f"static PyObject *\n"
                f"{_ns_reset_fn}({Component}Object *self,"
                f" PyObject *Py_UNUSED(ignored))\n"
                f"{{\n"
                f"    if (!self->handle) {{\n"
                f'        PyErr_SetString(PyExc_RuntimeError, "destroyed");\n'
                f"        return NULL;\n"
                f"    }}\n"
                f"    {csym}_reset(self->handle);\n"
                f"    Py_RETURN_NONE;\n"
                f"}}"
            ),
            "builtin_reset_pmd": (
                f'    {{"reset",    (PyCFunction){_ns_reset_fn},'
                f"    METH_NOARGS,\n"
                f"     {_reset_rt}}},\n"
            ),
            "builtin_reset_decl": (
                f"/**\n"
                f" * @brief Reset {Component} to its post-create state.\n"
                f" * @param state  Must be non-NULL.\n"
                f" */\n"
                f"void {csym}_reset({csym}_state_t *state);"
            ),
            "builtin_reset_pyi": (
                "\n    def reset(self) -> None:\n" + _reset_pyi
            ),
        }
        if init_params or array_args:
            base.update(
                _build_no_state_init_ctx(
                    component,
                    Component,
                    list(init_params),
                    list(array_args),
                    init_post_parse_impl=init_post_parse_impl,
                    create_fn=create_fn,
                    csym=csym,
                    create_why=create_why,
                )
            )
        elif create_why:
            # gh-2552: `create(void)` becomes `create(const char **why)`.
            base.update(
                create_params=WHY_C_PARAM,
                create_param_docs=WHY_PARAM_DOC_LINE,
                create_line=f"    self->handle = {_create}({WHY_C_ARG});\n",
                c_create_args="NULL",
                c_create_seeds=[(None, "NULL")],
                bench_create_stmt=(
                    f"    {csym}_state_t *obj = {_create}(NULL);"
                ),
            )
        # gh-1857: nothing in the stub's body reads a constructor parameter.
        base["create_assignments"] = _stub_body(
            base["create_assignments"], base["create_params"]
        )
        base.update(_reset_wrapper_slots(component, csym=csym))
        if opaque_fields:
            base["state_struct_fields"] = "\n".join(
                f"    {ct} {name};" for name, ct in opaque_fields
            )
        base["state_struct_decl"] = _state_struct_decl(
            component,
            Component,
            base["state_struct_fields"] + "\n",
            opaque_state,
            _create,
            csym=csym,
        )
        base["state_struct_def"] = _state_struct_def(
            component, base["state_struct_fields"] + "\n", opaque_state
        )
        base.update(
            _ctor_seed_slots(
                component,
                list(init_params),
                Component,
                base.get("py_create_parts", []),
                csym=csym,
            )
        )
        return _apply_no_reset(_with_why_local(base, create_why), no_reset)

    for name, ct, dflt in state_vars:
        # gh-1514: one answer for the CLI flag and the manifest entry.
        why = T.state_type_error(name, ct)
        if why is not None:
            raise ValueError(why)
        # gh-1946: and one for a default Python has no spelling of, named
        # here rather than at the first Python face that renders it.
        why = T.literal_default_error(ct, dflt)
        if why:
            raise Refusal(f"state field '{name}': {why}")

    scalar_vars, array_info = state_accessor_vars(state_vars)

    # When the user supplies ``init_params``, those drive the constructor
    # signature instead of state-field names — state stays internal and the
    # user manages it via ``create_impl`` / setters (gh-69). Hiding every
    # scalar from the ctor avoids generating ``obj->fd = fd;`` lines that
    # reference parameters that no longer exist.
    if init_params:
        ctor_scalars: list = []
        hidden_scalars = list(scalar_vars)
    else:
        ctor_scalars = [v for v in scalar_vars if v[0] not in no_ctor_names]
        hidden_scalars = [v for v in scalar_vars if v[0] in no_ctor_names]

    # ── CORE_H: state_struct_fields ─────────────────────────────────────

    struct_field_lines = []
    for name, ct, _ in state_vars:
        parsed = parse_array_type(ct)
        if parsed:
            struct_field_lines.append(f"    {parsed[0]} {name}[{parsed[1]}];")
        else:
            struct_field_lines.append(f"    {ct} {name};")
    for name, ct in opaque_fields:
        struct_field_lines.append(f"    {ct} {name};")
    state_struct_fields = "\n".join(struct_field_lines)

    _aa = list(array_args)
    _aa_ctypes = [(_ARRAY_DTYPE[dt][0], _ARRAY_DTYPE[dt][1]) for _, dt in _aa]

    arr_param_parts = [
        f"const {ct} *{name}, size_t {name}_len"
        for (name, _), (ct, __) in zip(_aa, _aa_ctypes)
    ]
    scalar_param_parts = [f"{ct} {name}" for name, ct, _ in ctor_scalars]
    # gh-2552: the trailing `const char **why`, as in
    # `_build_no_state_init_ctx`; the call and the seed take it below.
    all_param_parts = (
        arr_param_parts
        + scalar_param_parts
        + ([WHY_C_PARAM] if create_why else [])
    )
    create_params = c_param_list(all_param_parts)

    arr_doc_parts = [
        f" * @param {name}  Input {dt} array (length passed as {name}_len)."
        for (name, dt) in _aa
    ]
    scalar_doc_parts = [
        f" * @param {name}  Initial {name} (default: {dflt})."
        for name, _, dflt in ctor_scalars
    ]
    all_docs = (
        arr_doc_parts
        + scalar_doc_parts
        + ([WHY_PARAM_DOC_LINE] if create_why else [])
    )
    create_param_docs = (
        "\n".join(all_docs)
        or " * @param (none)  All array fields initialise to zero."
    )

    # ── CORE_H: getter_setter_decls ─────────────────────────────────────

    decl_parts = []
    for name, ct, _ in scalar_vars:
        decl_parts.append(
            f"/**\n"
            f" * @brief Get current {name}.\n"
            f" * @param state  Must be non-NULL.\n"
            f" */\n"
            f"{ct} {CSYM.property_getter(csym, name)}"
            f"(const {csym}_state_t *state);\n"
            f"\n"
            f"/**\n"
            f" * @brief Set {name}.\n"
            f" * @param state  Must be non-NULL.\n"
            f" * @param val    New value.\n"
            f" */\n"
            f"void {csym}_set_{name}"
            f"({csym}_state_t *state, {ct} val);"
        )
    for name, elem_ct, size in array_info:
        decl_parts.append(
            f"/**\n"
            f" * @brief Copy {name} into dest.\n"
            f" * @param state  Must be non-NULL.\n"
            f" * @param dest   Output buffer of length {size}.\n"
            f" */\n"
            f"void {CSYM.property_getter(csym, name)}"
            f"(const {csym}_state_t *state, {elem_ct} *dest);\n"
            f"\n"
            f"/**\n"
            f" * @brief Get a read-only pointer to {name}.\n"
            f" * @param state  Must be non-NULL.\n"
            f" * @return Pointer valid until {csym}_destroy() is called.\n"
            f" */\n"
            f"const {elem_ct} *{CSYM.property_getter(csym, name)}_view"
            f"(const {csym}_state_t *state);\n"
            f"\n"
            f"/**\n"
            f" * @brief Set {name} from src.\n"
            f" * @param state  Must be non-NULL.\n"
            f" * @param src    Source buffer of length {size}.\n"
            f" */\n"
            f"void {csym}_set_{name}"
            f"({csym}_state_t *state, const {elem_ct} *src);"
        )
    getter_setter_decls = "\n\n".join(decl_parts)

    # ── CORE_C: assignments ─────────────────────────────────────────────

    create_assign_lines = [f"    obj->{n} = {n};" for n, _, _ in ctor_scalars]
    create_assign_lines += [
        f"    obj->{n} = {dflt};" for n, _, dflt in hidden_scalars
    ]
    for name, _, size in array_info:
        create_assign_lines.append(
            f"    memset(obj->{name}, 0, sizeof(obj->{name}));"
        )
    create_assignments = "\n".join(create_assign_lines)

    # gh-1938: reset() restores EVERY declared field. A field it should
    # keep is the author's to say, through `reset_impl` (gh-1882) -- an
    # unreachable `roles` "config" path that skipped one here is gone.
    reset_assign_lines = [
        f"    state->{n} = {dflt};" for n, _, dflt in scalar_vars
    ] + [
        f"    memset(state->{name}, 0, sizeof(state->{name}));"
        for name, _, _ in array_info
    ]
    # gh-1857: with nothing to restore (no field at all) the body never
    # reads `state`, and says so rather than warn.
    if not reset_assign_lines:
        reset_assign_lines.append("    (void)state;")
    reset_assignments = "\n".join(reset_assign_lines)

    # ── CORE_C: getter_setter_impls ─────────────────────────────────────

    impl_parts = []
    for name, ct, _ in scalar_vars:
        impl_parts.append(
            f"{ct}\n"
            f"{CSYM.property_getter(csym, name)}"
            f"(const {csym}_state_t *state)\n"
            f"{{\n"
            f"    return state->{name};\n"
            f"}}\n"
            f"\n"
            f"void\n"
            f"{csym}_set_{name}"
            f"({csym}_state_t *state, {ct} val)\n"
            f"{{\n"
            f"    state->{name} = val;\n"
            f"}}"
        )
    for name, elem_ct, size in array_info:
        impl_parts.append(
            f"void\n"
            f"{CSYM.property_getter(csym, name)}"
            f"(const {csym}_state_t *state, {elem_ct} *dest)\n"
            f"{{\n"
            f"    memcpy(dest, state->{name},"
            f" {size} * sizeof({elem_ct}));\n"
            f"}}\n"
            f"\n"
            f"const {elem_ct} *\n"
            f"{CSYM.property_getter(csym, name)}_view"
            f"(const {csym}_state_t *state)\n"
            f"{{\n"
            f"    return state->{name};\n"
            f"}}\n"
            f"\n"
            f"void\n"
            f"{csym}_set_{name}"
            f"({csym}_state_t *state, const {elem_ct} *src)\n"
            f"{{\n"
            f"    memcpy(state->{name}, src,"
            f" {size} * sizeof({elem_ct}));\n"
            f"}}"
        )
    getter_setter_impls = "\n\n".join(impl_parts)

    # ── EXT_C: init parse block ─────────────────────────────────────────

    # gh-2992: as in `_build_no_state_init_ctx` -- the kwlist, the stub's
    # `__init__` and the class docstring's `Parameters` read this one list.
    ctor_names = [
        *(name for name, _ in _aa),
        *(name for name, _, __ in ctor_scalars),
    ]
    init_kwlist = ", ".join([*(f'"{n}"' for n in ctor_names), "NULL"])

    local_lines = [f"    PyObject *{name}_obj = NULL;" for name, _ in _aa]
    post_lines = []
    parse_args = [f"&{name}_obj" for name, _ in _aa]
    scalar_fmts: list[str] = []
    for name, ct, dflt in ctor_scalars:
        # gh-2220: through the one tuple-parse slot. This spelled the parse
        # itself, beside the slot -- gh-377 / gh-1561's seed and gh-2144's
        # narrowing were already the slot's own -- so a `size_t` field kept
        # the masking `K` after the slot dropped it. gh-2144: the refusal
        # runs before any array argument is acquired, so it has nothing to
        # release.
        decl, fmt, addr, conv = _scalar_arg_c(
            name, ct, dflt or "", fail="return -1;"
        )
        local_lines.append(decl)
        if conv:
            post_lines.append(conv)
        parse_args.append(addr)
        scalar_fmts.append(fmt)
    init_locals = "\n".join(local_lines)
    init_post_parse = ("\n".join(post_lines) + "\n") if post_lines else ""

    array_fmt = "O" * len(_aa)
    scalar_fmt_str = "".join(scalar_fmts)
    if ctor_scalars:
        init_parse_fmt = array_fmt + "|" + scalar_fmt_str
    else:
        init_parse_fmt = array_fmt or "|"

    init_parse_args = ", ".join(parse_args)

    arr_call_parts = [
        f"(const {ct} *)PyArray_DATA({name}_arr), {name}_len"
        for (name, _), (ct, __) in zip(_aa, _aa_ctypes)
    ]
    scalar_call_parts = [name for name, _, __ in ctor_scalars]
    create_call_args = ", ".join(
        arr_call_parts
        + scalar_call_parts
        + ([WHY_C_ARG] if create_why else [])
    )

    if _aa or ctor_scalars:
        post_str = ("\n".join(post_lines) + "\n") if post_lines else ""
        init_parse_block = (
            f"    static char *kwlist[] = {{{init_kwlist}}};\n"
            f"{init_locals}\n"
            f"\n"
            f"    if (!PyArg_ParseTupleAndKeywords(args, kwds,"
            f' "{init_parse_fmt}", kwlist,\n'
            f"                                     {init_parse_args}))\n"
            f"        return -1;\n"
            f"{post_str}"
        )
    else:
        init_parse_block = "    (void)args;\n    (void)kwds;\n"

    # ── EXT_C: array-arg post-parse ─────────────────────────────────────

    aapb_lines: list[str] = []
    already_allocated: list[str] = []
    for (name, _), (ct, npy_enum) in zip(_aa, _aa_ctypes):
        cleanup = "".join(f" Py_DECREF({n}_arr);" for n in already_allocated)
        aapb_lines.append(
            f"    PyArrayObject *{name}_arr ="
            f"\n        {_coerce.array_arg(f'{name}_obj', npy_enum, 'NPY_ARRAY_C_CONTIGUOUS', name)};\n"
            f"    if (!{name}_arr) {{{cleanup} return -1; }}\n"
            f"    size_t {name}_len = (size_t)PyArray_SIZE({name}_arr);\n"
        )
        already_allocated.append(name)
    array_args_parse_block = "".join(aapb_lines)
    array_args_decref = "".join(
        f"    Py_DECREF({name}_arr);\n" for name, _ in _aa
    )

    # gh-2564: `(param name, C seed)` per create() argument, as the
    # init-param path builds them: every array arg, then every ctor scalar,
    # then the `why` (named None).
    c_create_seeds: "list[tuple[str | None, str]]" = (
        [(name, "NULL, 0") for name, _ in _aa]
        + [(n, dflt) for n, _, dflt in ctor_scalars]
        + ([(None, "NULL")] if create_why else [])
    )
    c_create_args = ", ".join(seed for _, seed in c_create_seeds)

    _NP_PY_TYPE: dict[str, str] = {
        "float32": "np.float32",
        "float64": "np.float64",
        "complex64": "np.complex64",
        "complex128": "np.complex128",
        "int8": "np.int8",
        "int16": "np.int16",
        "int32": "np.int32",
        "int64": "np.int64",
        "uint8": "np.uint8",
        "uint16": "np.uint16",
        "uint32": "np.uint32",
        "uint64": "np.uint64",
    }
    # gh-610: keyword construction — see the analogous fix in
    # _build_no_state_init_ctx for the full rationale.
    py_arr_args = [
        f"{aname}=np.zeros(1, dtype={_NP_PY_TYPE[dt]})" for aname, dt in _aa
    ]

    # ── EXT_C: getter/setter methods ────────────────────────────────────

    guard = (
        "    if (!self->handle) {\n"
        '        PyErr_SetString(PyExc_RuntimeError, "destroyed");\n'
        "        return NULL;\n"
        "    }\n"
    )
    method_parts = []
    for name, ct, _ in scalar_vars:
        meta = _CTYPE_META[ct]
        to_py = meta["to_py"](
            f"{CSYM.property_getter(csym, name)}(self->handle)"
        )
        getter = (
            f"static PyObject *\n"
            f"{Component}_get_{name}(\n"
            f"    {Component}Object *self, PyObject *Py_UNUSED(ignored))\n"
            f"{{\n"
            f"{guard}"
            f"    return {to_py};\n"
            f"}}"
        )
        # gh-2220: through the one tuple-parse slot, which this spelled
        # beside it (so a `size_t` field kept the masking `K`). gh-2144:
        # refused by the field's name, which `set_<name>` says.
        decl, fmt, addr, conv = _scalar_arg_c(
            "v", ct, fail="return NULL;", meta=meta, label=name
        )
        setter = (
            f"static PyObject *\n"
            f"{Component}_set_{name}(\n"
            f"    {Component}Object *self, PyObject *args)\n"
            f"{{\n"
            f"{guard}"
            f"{decl}\n"
            f'    if (!PyArg_ParseTuple(args, "{fmt}", {addr}))\n'
            f"        return NULL;\n"
            + (f"{conv}\n" if conv else "")
            + _inflight.recheck(
                "self", f"{csym}_set_{name}(self->handle, v)", ""
            )
            + f"    {csym}_set_{name}(self->handle, v);\n"
            f"    Py_RETURN_NONE;\n"
            f"}}"
        )
        method_parts.append(getter + "\n\n" + setter)

    # gh-1761: the row's `str_hint`, read once by `_config.state_str_hints`
    # through `_coerce.str_hint` -- the reader every array face shares.
    _str_hints = str_hints or {}
    for name, elem_ct, size in array_info:
        npy_enum = _NP_DTYPE_ENUM[elem_ct]
        ptr_cast = f"({elem_ct} *)"
        const_ptr_cast = f"(const {elem_ct} *)"

        copy_getter = (
            f"static PyObject *\n"
            f"{Component}_get_{name}(\n"
            f"    {Component}Object *self, PyObject *Py_UNUSED(ignored))\n"
            f"{{\n"
            f"{guard}"
            f"    npy_intp dims[] = {{{size}}};\n"
            f"    PyObject *arr = PyArray_SimpleNew(1, dims, {npy_enum});\n"
            f"    if (!arr) return NULL;\n"
            f"    {CSYM.property_getter(csym, name)}(self->handle,\n"
            f"        {ptr_cast}PyArray_DATA((PyArrayObject *)arr));\n"
            f"    return arr;\n"
            f"}}"
        )
        # The returned array borrows the state struct's memory, so it MUST
        # pin something or it is a dangling pointer the moment the caller
        # drops the object. It previously pinned nothing at all -- `del obj`
        # left the view reading freed memory, silently, guarded only by a
        # docstring. Pinning `self` matches the `buf_field` property
        # (_context/_methods.py) and is the rule in docs/memory-ownership.md:
        # a borrowed view pins whatever keeps its memory alive.
        #
        # SetBaseObject STEALS the reference, hence the explicit Py_INCREF.
        # It does not survive an explicit destroy() -- that frees the state
        # while the base still pins only the wrapper -- which is why the
        # accessor stays read-only and says so in its docstring.
        view_getter = (
            f"static PyObject *\n"
            f"{Component}_get_{name}_view(\n"
            f"    {Component}Object *self, PyObject *Py_UNUSED(ignored))\n"
            f"{{\n"
            f"{guard}"
            + _borrow_view_c(
                f"{CSYM.property_getter(csym, name)}_view(self->handle)",
                size,
                npy_enum,
                writeable=False,
                who=f"{Component}.get_{name}_view",
            )
            + "\n}"
        )
        array_setter = (
            f"static PyObject *\n"
            f"{Component}_set_{name}(\n"
            f"    {Component}Object *self, PyObject *args)\n"
            f"{{\n"
            f"{guard}"
            f"    PyObject *in_obj = NULL;\n"
            f'    if (!PyArg_ParseTuple(args, "O", &in_obj))\n'
            f"        return NULL;\n"
            f"    PyArrayObject *arr =\n"
            f"        {_coerce.array_arg('in_obj', npy_enum, 'NPY_ARRAY_C_CONTIGUOUS', name, _str_hints.get(name, ''))};\n"
            f"    if (!arr) return NULL;\n"
            f"    if (PyArray_SIZE(arr) != {size}) {{\n"
            f"        PyErr_Format(PyExc_ValueError,\n"
            f'            "{name} requires exactly {size} elements,'
            f' got %zd",\n'
            f"            (Py_ssize_t)PyArray_SIZE(arr));\n"
            f"        Py_DECREF(arr);\n"
            f"        return NULL;\n"
            f"    }}\n"
            + _inflight.recheck(
                "self",
                f"{csym}_set_{name}(self->handle, arr)",
                "Py_DECREF(arr);",
            )
            + f"    {csym}_set_{name}(self->handle,\n"
            f"        {const_ptr_cast}PyArray_DATA(arr));\n"
            f"    Py_DECREF(arr);\n"
            f"    Py_RETURN_NONE;\n"
            f"}}"
        )
        method_parts.append(
            copy_getter + "\n\n" + view_getter + "\n\n" + array_setter
        )

    getter_setter_methods_c = "\n\n".join(method_parts)

    # ── EXT_C: PyMethodDef ───────────────────────────────────────────────

    def _rt(fn: str, canned: str) -> str:
        """The runtime doc for one accessor -- header brief when authored."""
        blk = accessor_block(csym, fn, doc_blocks)
        if blk and blk.verbatim:  # gh-2498: a view's whole docstring
            return _build_ml_doc(render_runtime_doc(blk, fn, [], "None"))
        if blk and blk.brief:
            return _build_ml_doc([blk.brief])
        return _build_ml_doc([accessor_canned(fn, canned, doc_blocks, csym)])

    pmd_lines = []
    for name, _, __ in scalar_vars:
        pmd_lines += [
            f'    {{"get_{name}",',
            f"     (PyCFunction){Component}_get_{name}, METH_NOARGS,",
            f"     {_rt(f'get_{name}', f'Get {name}.')}}},",
            f'    {{"set_{name}",',
            f"     (PyCFunction){Component}_set_{name}, METH_VARARGS,",
            f"     {_rt(f'set_{name}', f'Set {name}.')}}},",
        ]
    for name, elem_ct, size in array_info:
        py_type = _CTYPE_META[elem_ct]["py_type"]
        pmd_lines += [
            f'    {{"get_{name}",',
            f"     (PyCFunction){Component}_get_{name}, METH_NOARGS,",
            f'     "Return a copy of {name} as {py_type} ndarray (length {size})."}},',
            f'    {{"get_{name}_view",',
            f"     (PyCFunction){Component}_get_{name}_view, METH_NOARGS,",
            f'     "Return read-only view of {name}. Valid until destroy()."}},',
            f'    {{"set_{name}",',
            f"     (PyCFunction){Component}_set_{name}, METH_VARARGS,",
            f'     "Set {name} from {py_type} array of length {size}."}},',
        ]
    getter_setter_pymethoddef = "\n".join(pmd_lines)
    if pmd_lines:
        getter_setter_pymethoddef += "\n"

    # ── PYI ─────────────────────────────────────────────────────────────

    # gh-… stub conformance: a scalar state var crosses as a Python builtin
    # (the getter returns PyFloat_FromDouble / PyLong_From…), so its ctor
    # param, getter return and setter param annotate as float/int/complex, not
    # the numpy dtype. Annotating `np.float64 = 1.0` was both wrong and a mypy
    # error. Arrays keep NDArray[np.<dtype>] below. This matches the module
    # generator (`_stubs._py`) and the runtime.
    # gh-2992: the `--array-arg`s lead, as they lead the kwlist.
    init_params_pyi = ", ".join(
        [
            f"{name}: {T.array_param_annotation(ct + '[]')}"
            for (name, _), (ct, __) in zip(_aa, _aa_ctypes)
        ]
        + [
            f"{name}: {scalar_py_annotation(ct)} = {_py_default(ct, dflt)}"
            for name, ct, dflt in ctor_scalars
        ]
    )

    # gh-1488: a header constant is documented by its C name. The signature
    # beside it says `...`, and the prose is where a reader learns what that
    # stands for; "default ..." would say nothing at all.
    # gh-2703: through the one clause every face appends.
    pyi_param_docs = "\n".join(
        "    "
        + defaulted_ann(
            f"{name} : {scalar_py_annotation(ct)}",
            dflt.strip()
            if T.is_c_only_default(ct, dflt)
            else _py_default(ct, dflt),
        )
        + f"\n        {name} state variable."
        for name, ct, dflt in ctor_scalars
    )

    getter_setter_stubs_pyi = state_accessor_stubs(
        scalar_vars, array_info, csym, doc_blocks
    )

    # ── Shared: create args ──────────────────────────────────────────────

    # gh-1488: a field whose default is a header constant is left out of the
    # call, so the binding's own default -- the constant -- is what runs. Every
    # state-var parameter is optional, which is what makes omitting one exact
    # rather than a guess; restating it wrote `Gate(threshold=LVL_INFO)`, a
    # NameError in the test, the benchmark and the doctest alike.
    py_create_parts = py_arr_args + [
        f"{name}={_py_default(ct, dflt)}"
        for name, ct, dflt in ctor_scalars
        if not T.is_c_only_default(ct, dflt)
    ]
    py_create_args = ", ".join(py_create_parts)
    # gh-2514: the tests' construction, held to 79 columns.
    test_obj = py_new(f"        obj = {Component}(", py_create_parts)

    # ── PYTEST: getter_setter_test_py ────────────────────────────────────

    gs_lines = [test_obj]
    # gh-1105: assert the POST-CONSTRUCTION value only when jm knows it.
    #
    # It knows it for the state-var constructor: jm generates that create()
    # whole, and the assignment being asserted is jm's own. With init_params
    # the constructor takes the author's arguments, and jm scaffolds a
    # create() that ignores them — using them is the entire point, and the
    # moment the author does, any state they DERIVE makes this assertion a
    # guess about their code. `errors_warnings` computes all three of its
    # fields from `capacity`/`slots`, so every one of these lines is false
    # there.
    #
    # The round-trip is kept either way. It is what an accessor test is for;
    # the initial value is `test_create`'s business. gh-1882 applied the same
    # reasoning to `test_reset`: reset() returns to the post-create state, so
    # under init_params its declared-default assertions were this guess too.
    # gh-2959: and under `create_impl` the body is not jm's at all.
    _assert_initial = not (init_params or create_impl)
    for name, ct, dflt in scalar_vars:
        meta = _CTYPE_META[ct]
        iv = _py_default(ct, dflt)
        sv = _py_sample_val(meta, ct)
        # gh-1488: a header constant has no Python value to compare against.
        # `test_reset` still pins it, by reading it back from the object.
        _known = _assert_initial and not T.is_c_only_default(ct, dflt)
        # gh-1883: a `float _Complex` holds `0.1 + 0.2j` as rounded as a
        # `float` holds `0.1`, so both compare within `_approx`; Python has
        # no spelling of the C cast `_c_held_default` uses.
        if meta["kind"] in _ROUNDING_KINDS:
            gs_lines += (
                [f"        assert obj.get_{name}() == _approx({iv})"]
                if _known
                else []
            ) + [
                f"        obj.set_{name}({sv})",
                f"        assert obj.get_{name}() == _approx({sv})",
            ]
        else:
            gs_lines += (
                [f"        assert {_py_eq(f'obj.get_{name}()', iv)}"]
                if _known
                else []
            ) + [
                f"        obj.set_{name}({sv})",
                f"        assert {_py_eq(f'obj.get_{name}()', sv)}",
            ]
    for name, elem_ct, size in array_info:
        np_dtype = _CTYPE_META[elem_ct]["py_type"].replace("np.", "")
        gs_lines += [
            f"        _arr = np.zeros({size}, dtype=np.{np_dtype})",
            "        _arr[0] = 1",
            f"        obj.set_{name}(_arr)",
            f"        _got = obj.get_{name}()",
            "        assert _got[0] == _approx(1)",
            f"        _view = obj.get_{name}_view()",
            '        assert not _view.flags["WRITEABLE"]',
            "        assert _view[0] == _approx(1)",
        ]
    if len(gs_lines) == 1:
        # gh-1478: no accessor to round-trip (every field a buffer or
        # opaque), and a body that only builds `obj` is ruff's `F841`.
        gs_lines.append("        assert obj is not None")
    getter_setter_test_py = "\n".join(gs_lines)

    # ── PYTEST: reset_test_py ────────────────────────────────────────────

    rs_lines = [test_obj]
    if _authors_reset:
        # gh-1882: an author's reset() may keep a field on purpose -- a delay
        # line keeps its `length` -- so asserting the declared defaults is a
        # guess, and a scaffold that fails its own tests. Prove it runs. The
        # construction line stays first: gh-1105 re-stamps it below.
        rs_lines.append("        obj.reset()")
    else:
        # gh-1488: what "the declared default" is, for a field declared with
        # a header constant, is only knowable at runtime -- so read it off
        # the fresh object before the setters below overwrite it. Omitted
        # from the call, the constant is what the constructor used, so this
        # is the constant.
        _c_only = [
            name
            for name, ct, dflt in scalar_vars
            if T.is_c_only_default(ct, dflt)
        ]
        for name in _c_only:
            rs_lines.append(f"        _{name}0 = obj.get_{name}()")
        for name, ct, _ in scalar_vars:
            rs_lines.append(
                f"        obj.set_{name}({_py_sample_val(_CTYPE_META[ct], ct)})"
            )
        for name, elem_ct, size in array_info:
            np_dtype = _CTYPE_META[elem_ct]["py_type"].replace("np.", "")
            rs_lines.append(
                f"        obj.set_{name}(np.ones({size}, dtype=np.{np_dtype}))"
            )
        rs_lines.append("        obj.reset()")
        for name, ct, dflt in scalar_vars:
            meta = _CTYPE_META[ct]
            iv = f"_{name}0" if name in _c_only else _py_default(ct, dflt)
            if meta["kind"] in _ROUNDING_KINDS:
                rs_lines.append(
                    f"        assert obj.get_{name}() == _approx({iv})"
                )
            else:
                rs_lines.append(
                    f"        assert {_py_eq(f'obj.get_{name}()', iv)}"
                )
        for name, elem_ct, _ in array_info:
            rs_lines.append(
                f"        assert obj.get_{name}()[0] == _approx(0)"
            )
    reset_test_py = "\n".join(rs_lines)

    # ── CTEST: getter_setter_test_c ──────────────────────────────────────

    cgs_lines: list[str] = []
    for name, ct, dflt in scalar_vars:
        sv = _c_set_val(ct)
        # gh-1105: the C face of the same rule as `gs_lines` above — assert
        # the post-construction value only where jm generated the constructor
        # that produces it. Fixing the Python accessor test and leaving this
        # one is the peer-drift this repo keeps paying for.
        cgs_lines.append(f"    /* {name}: getter / setter */")
        if _assert_initial:
            # gh-1883: what the field HOLDS, not the literal: a float given
            # `0.1` stores `(float)0.1`, never equal to the double `0.1`.
            held = _c_held_default(ct, dflt)
            cgs_lines.append(
                f"    CHECK({CSYM.property_getter(csym, name)}(obj) == {held});"
            )
        cgs_lines += [
            f"    {csym}_set_{name}(obj, {sv});",
            f"    CHECK({CSYM.property_getter(csym, name)}(obj) == {sv});",
            "",
        ]
    for name, elem_ct, size in array_info:
        sv = _c_set_val(elem_ct)
        cgs_lines += [
            f"    /* {name}: getter / setter */",
            "    {",
            f"        {elem_ct} src[{size}], dst[{size}];",
            f"        src[0] = {sv};",
            f"        {csym}_set_{name}(obj, src);",
            f"        {CSYM.property_getter(csym, name)}(obj, dst);",
            f"        CHECK(dst[0] == {sv});",
            "    }",
            "",
        ]
    getter_setter_test_c = "\n".join(cgs_lines).rstrip()

    # ── CTEST: reset_test_c ──────────────────────────────────────────────

    rst_lines = ["    /* reset restores defaults */"]
    for name, ct, _ in scalar_vars:
        rst_lines.append(f"    {csym}_set_{name}(obj, {_c_set_val(ct)});")
    for name, elem_ct, size in array_info:
        sv = _c_set_val(elem_ct)
        rst_lines += [
            "    {",
            f"        {elem_ct} ones[{size}];",
            f"        size_t i_; for (i_ = 0; i_ < {size}; i_++) ones[i_] = {sv};",
            f"        {csym}_set_{name}(obj, ones);",
            "    }",
        ]
    rst_lines.append(f"    {csym}_reset(obj);")
    for name, ct, dflt in scalar_vars:
        # gh-1883: the reset assignment rounds exactly as create's did.
        rst_lines.append(
            f"    CHECK({CSYM.property_getter(csym, name)}(obj)"
            f" == {_c_held_default(ct, dflt)});"
        )
    for name, elem_ct, size in array_info:
        zero = _CTYPE_META[elem_ct]["zero"]
        rst_lines += [
            "    {",
            f"        {elem_ct} buf[{size}];",
            f"        {CSYM.property_getter(csym, name)}(obj, buf);",
            f"        CHECK(buf[0] == {zero});",
            "    }",
        ]
    # gh-1882: the C face of `reset_test_py`'s rule, and the same call-only
    # test a no-state object gets -- the author's body decides what holds.
    reset_test_c = (
        _reset_call_test_c(csym) if _authors_reset else "\n".join(rst_lines)
    )

    result: dict[str, str] = {
        "state_struct_decl": _state_struct_decl(
            component,
            Component,
            state_struct_fields + "\n",
            opaque_state,
            _create,
            csym=csym,
        ),
        "state_struct_def": _state_struct_def(
            component, state_struct_fields + "\n", opaque_state
        ),
        "state_struct_fields": state_struct_fields,
        "create_params": create_params,
        "create_param_docs": create_param_docs,
        "alt_create_decls": "",  # gh-1827: init_params override these
        "alt_create_impls": "",
        "getter_setter_decls": getter_setter_decls,
        "create_assignments": create_assignments,
        "reset_assignments": reset_assignments,
        "destroy_impl": "",
        "getter_setter_impls": getter_setter_impls,
        "init_kwlist": init_kwlist,
        "ctor_names": ctor_names,
        "init_locals": init_locals,
        "init_post_parse": init_post_parse,
        "init_parse_fmt": init_parse_fmt,
        "init_parse_args": init_parse_args,
        "init_parse_block": init_parse_block,
        "create_call_args": create_call_args,
        "create_line": (
            f"    self->handle = {_create}({create_call_args});\n"
        ),
        # gh-1021: default here as in the no_state branch above —
        # make_enum_tables_ctx overwrites it on the paths that render a
        # type whose methods or properties reference an [[enum]].
        "enum_tables": "",
        "getter_setter_methods_c": getter_setter_methods_c,
        "getter_setter_pymethoddef": getter_setter_pymethoddef,
        "init_params_pyi": init_params_pyi,
        # gh-623: a state-driven ctor takes no path (`path` is an init-param
        # type only), so the default is empty; the init_params branch below
        # overrides it via _CTOR_OVERRIDE_KEYS when one is declared.
        "pyi_os_import": "",
        "pyi_any_typing": "",
        "pyi_object_imports": "",
        "pyi_param_docs": pyi_param_docs,
        "getter_setter_stubs_pyi": getter_setter_stubs_pyi,
        "py_create_args": py_create_args,
        "py_create_parts": py_create_parts,
        **py_new_slots(Component, py_create_parts),
        "getter_setter_test_py": getter_setter_test_py,
        "reset_test_py": reset_test_py,
        "getter_setter_test_py_pure": (
            getter_setter_test_py.replace("        ", "    ").replace(
                "_approx(", "pytest.approx("
            )
        ),
        "reset_test_py_pure": (
            reset_test_py.replace("        ", "    ").replace(
                "_approx(", "pytest.approx("
            )
        ),
        "c_create_args": c_create_args,
        "c_create_seeds": c_create_seeds,
        # gh-181: on this path an empty c_create_args means the object has no
        # init params, i.e. a `create(void)` — so `<comp>_create()` is callable
        # and the bench must declare `obj` (else the unconditional destroy(obj)
        # below references an undeclared variable and the bench fails to build).
        "bench_create_stmt": (
            f"    {csym}_state_t *obj = {_create}({c_create_args});"
        ),
        # gh-1328: see the twin in `_build_no_state_init_ctx`. One slot names
        # the constructor for every C face.
        "create_name": _create,
        "bench_destroy_stmt": f"    {csym}_destroy(obj);",
        "getter_setter_test_c": getter_setter_test_c,
        "reset_test_c": reset_test_c,
        # ComponentW is the wrapper-function prefix.
        "ComponentW": Component,
        "array_args_parse_block": array_args_parse_block,
        "array_args_decref": array_args_decref,
        "method_decls": "",
        "capsule_owner_fields": "",  # gh-790
        "capsule_owner_free": "",
        "extra_buf_fields": "",
        "extra_buf_free": "",
        "extra_buf_alloc": "",
        "extra_methods_c": "",
        "extra_methods_pymethoddef": "",
        "getset_def": "",
        "tp_getset_decl": "",
        "property_decls": "",
        "property_struct_fields": "",
        "builtin_reset_c": (
            f"static PyObject *\n"
            f"{Component}_reset({Component}Object *self,"
            f" PyObject *Py_UNUSED(ignored))\n"
            f"{{\n"
            f"    if (!self->handle) {{\n"
            f'        PyErr_SetString(PyExc_RuntimeError, "destroyed");\n'
            f"        return NULL;\n"
            f"    }}\n"
            f"    {csym}_reset(self->handle);\n"
            f"    Py_RETURN_NONE;\n"
            f"}}"
        ),
        "builtin_reset_pmd": (
            f'    {{"reset",    (PyCFunction){Component}_reset,'
            f"    METH_NOARGS,\n"
            f"     {_reset_rt}}},\n"
        ),
        "builtin_reset_decl": (
            f"/**\n"
            f" * @brief Reset {Component} to its post-create state.\n"
            f" * @param state  Must be non-NULL.\n"
            f" */\n"
            f"void {csym}_reset({csym}_state_t *state);"
        ),
        "builtin_reset_pyi": ("\n    def reset(self) -> None:\n" + _reset_pyi),
    }
    # gh-69: when init_params are present, they replace state-field-driven
    # ctor signature and Python __init__ parsing. The state struct, getters,
    # setters, and reset tests stay intact — only the user-facing ctor and
    # the bench/create boilerplate are swapped.
    if init_params:
        # gh-122: an init-param sharing a name with a state var is seeded
        # from that var's default when it has none of its own. gh-2556 folded
        # the rebuild that did this here -- a third builder of the same call,
        # which dropped every kind it did not list and restated each default
        # -- into the one builder, as its `seed_defaults`.
        _init_ctx = _build_no_state_init_ctx(
            component,
            Component,
            list(init_params),
            list(array_args),
            init_post_parse_impl=init_post_parse_impl,
            create_fn=create_fn,
            csym=csym,
            create_why=create_why,
            seed_defaults={n: d for n, _, d in state_vars},
        )
        _CTOR_OVERRIDE_KEYS = (
            "create_params",
            "create_param_docs",
            # gh-1827: the dispatch / optional-array constructors travel with
            # the create() they stand beside.
            "alt_create_decls",
            "alt_create_impls",
            "alt_create_params",
            "init_kwlist",
            "ctor_names",
            "init_locals",
            "init_post_parse",
            "init_parse_fmt",
            "init_parse_args",
            "init_parse_block",
            "array_args_parse_block",
            "array_args_decref",
            "create_line",
            "create_call_args",
            "init_params_pyi",
            # gh-623: travels with init_params_pyi — the slot exists precisely
            # because a path init-param put `os.PathLike` in that signature, so
            # omitting it here would emit the annotation without its import.
            "pyi_os_import",
            "pyi_object_imports",
            "pyi_param_docs",
            "py_create_args",
            # gh-2514: and the arguments one by one, with every statement
            # built from them, or the templates construct with the state
            # half's arguments.
            "py_create_parts",
            *py_new_slots("", []),
            "c_create_args",
            # gh-2564: and the parameters it joins, which `jm app` reads.
            "c_create_seeds",
            "bench_create_stmt",
            # gh-1328: the ctor-override path rebuilds the create slots, so
            # the NAME has to come across with them or `result` keeps the
            # state half's -- the two prototypes would then disagree.
            "create_name",
            # gh-790: the borrowed-handle owner refs. This list is an explicit
            # allow-list, so a slot absent from it is silently dropped rather
            # than left unreplaced — the generated tp_init stored into a
            # struct member that the struct never declared, which is a
            # compile error with nothing pointing at this list.
            "capsule_owner_fields",
            "capsule_owner_free",
        )
        for _k in _CTOR_OVERRIDE_KEYS:
            if _k in _init_ctx:
                result[_k] = _init_ctx[_k]
        # gh-1105: the accessor and reset tests are built in the state half,
        # from ITS `py_create_args` — which is empty whenever init_params are
        # present, because `ctor_scalars` is cleared then. They embed a
        # construction and so belong to the ctor, but they are NOT in
        # `_CTOR_OVERRIDE_KEYS` and cannot be: `_build_no_state_init_ctx`'s
        # copies are the "no auto-state" placeholders, so overriding would
        # trade the real assertions for a `pass`.
        #
        # So the construction line is re-stamped rather than the slot
        # replaced. This is the failure mode that list's own comment warns
        # about — "a slot absent from it is silently dropped" — one step over:
        # present, kept, and built from the wrong half's data. Every other
        # generated test used `Obj(cap=0)` while these two used `Obj()`, which
        # a required init-param turns into a TypeError.
        _parts = result.get("py_create_parts", [])
        for _k, _ind in (
            ("getter_setter_test_py", "        "),
            ("reset_test_py", "        "),
            ("getter_setter_test_py_pure", "    "),
            ("reset_test_py_pure", "    "),
        ):
            _v = result.get(_k, "")
            # gh-2992: the state half's line passes its own arguments, the
            # `--array-arg`s: matching `Obj()` alone left those tests calling
            # the constructor without its required init-params.
            _stale = py_new(f"{_ind}obj = {Component}(", py_create_parts)
            if _v.startswith(_stale):
                result[_k] = (
                    py_new(f"{_ind}obj = {Component}(", _parts)
                    + _v[len(_stale) :]
                )
    # gh-1857: the stub reads only the state-field parameters it assigns
    # (`obj->k = k;`). Under init_params there are none -- `ctor_scalars` is
    # empty -- and an --array-arg is never assigned, so every other
    # parameter of the final prototype waits for the author.
    result["create_assignments"] = _stub_body(
        result["create_assignments"],
        result["create_params"],
        {n for n, _, _ in ctor_scalars},
    )
    result.update(
        _ctor_seed_slots(
            component,
            list(init_params),
            Component,
            result.get("py_create_parts", []),
            csym=csym,
        )
    )
    result.update(_reset_wrapper_slots(component, csym=csym))
    return _apply_no_reset(_with_why_local(result, create_why), no_reset)
