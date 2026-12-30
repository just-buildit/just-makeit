"""_stream — context builder for the generated ``stream()`` / ``__iter__``.

A *streamable* object (``--streamable``) drives its block producer through a
generated C iterator type so callers write::

    for blk in obj.stream(4096):
        consume(blk)

instead of the hand-rolled ``while len(b := obj.execute(4096)): ...`` loop.

The producer is the object's ``variable_output`` method when one exists
(blockwise: ``execute(block) -> array``, which yields a short/empty array when
drained), otherwise the built-in ``steps`` (source: ``steps(n) -> array``,
which never empties, so it streams forever unless ``count`` bounds it).  One
``tp_iternext`` loop covers both: it stops on an empty block or when the cap is
reached.

Every key defaults to ``""`` so a non-streamable object renders byte-identical
to a project built before this feature existed — no golden-output churn.

The emitted strings are fully resolved (component names substituted here), so
``_render.render`` never has to expand a placeholder nested inside another
key's value.
"""

from __future__ import annotations

from .._docstring import authored_doc_lines, authored_docstring
from .._docstring import docstring_literal
from ._parse import _build_ml_doc
from .._types import _CTYPE_META
from .._keys import truthy

# Keys consumed by templates/c/src/component_ext.c and templates/py/
# component.pyi.  All empty == not streamable (or no resolvable producer).
_EMPTY: dict[str, str] = {
    "stream_iter_block": "",
    "stream_def_entry": "",
    "stream_tp_iter": "",
    "stream_tp_async": "",
    "stream_type_ready": "",
    "stream_module_ready": "",
    "pyi_stream_typing": "",
    "pyi_stream_methods": "",
}


def _ndarray_hint(elem_ctype: str) -> str:
    """``NDArray[np.float32]``-style annotation for a producer's element type.

    A trailing ``[]`` (array return type) is stripped first; an unknown type
    degrades to ``NDArray[Any]`` rather than raising.
    """
    elem = elem_ctype[:-2] if elem_ctype.endswith("[]") else elem_ctype
    meta = _CTYPE_META.get(elem)
    return f"NDArray[{meta['py_type']}]" if meta else "NDArray[Any]"


def _resolve_producer(
    methods: list[dict], arg_type: str, return_type: str
) -> tuple[str, str] | None:
    """``(producer_method_name, element_ctype)`` or None when no shape fits.

    A ``variable_output`` method wins (blockwise); otherwise a void-arg object
    is a source driven by built-in ``steps``.  Anything else (e.g. a plain
    scalar step with no variable-output method) has no block producer yet, so
    ``stream()`` is simply not emitted until one is added.
    """
    for m in methods:
        if truthy(m.get("variable_output")):
            return m["name"], m.get("return_type", "float _Complex")
    if arg_type == "void" and return_type != "void":
        return "steps", return_type
    return None


def make_stream_ctx(
    component: str,
    Component: str,
    ComponentW: str,
    *,
    streamable: bool = False,
    async_stream: bool = False,
    methods: list[dict] | None = None,
    arg_type: str = "void",
    return_type: str = "void",
    default_block: "int | str | dict | None" = None,
    flag: "dict[str, str] | None" = None,
    hooks: bool = True,
    doc: str = "",
) -> dict[str, str]:
    """Template keys for the ``stream()`` generator + ``__iter__``.

    Returns all-empty keys (no codegen) unless *streamable* is set and a block
    producer is resolvable.  ``ComponentW`` is the wrapper-function prefix
    (``<Component>Obj`` for ``--no-state`` objects, ``<Component>`` otherwise);
    ``Component`` names the C iterator type so it stays stable across
    no-state/stateful objects.

    *default_block* is ``stream_block_default`` as the manifest has it. *flag*
    (``{name, method}``, gh-3172) adds the keyword *name*, under which the
    iterator drives *method* instead of the producer. *hooks* off leaves
    ``count`` and ``on_block`` out of ``stream()``. *doc*, when given, is the
    text both faces show for it, as written.
    """
    if not streamable:
        return dict(_EMPTY)
    producer = _resolve_producer(methods or [], arg_type, return_type)
    if producer is None:
        return dict(_EMPTY)
    name, elem = producer
    nd = _ndarray_hint(elem)
    from .. import _config as C

    block = C.stream_block(default_block, 1024)
    # gh-3172: the constant's value is C's to know, so a stub elides it.
    pyi_block = block if isinstance(block, int) else "..."
    # While an object is replayed its methods arrive one by one, so a flag
    # waits for the method it names; `stream_flag_errors` holds the manifest.
    alt = ""
    if flag and any(m["name"] == flag["method"] for m in methods or []):
        alt = flag["method"]
    fname = flag["name"] if flag and alt else ""

    iter_t = f"{Component}StreamIter"
    iter_ty = f"{Component}StreamIterType"
    obj_t = f"{Component}Object"

    # Async iteration (gh-206, opt-in via --async-stream): the same iterator
    # type also implements __aiter__/__anext__. __anext__ offloads the
    # GIL-holding producer call to the running loop's default executor, so a
    # `nogil` producer lets the event loop run while the kernel works; on drain
    # the executor callable raises StopAsyncIteration. All in C — no Python
    # wrapper class. Empty segments keep the sync-only output byte-identical.
    async_iter_funcs = ""
    async_iter_type_lines = ""
    async_obj_funcs = ""
    stream_tp_async = ""
    if async_stream:
        async_iter_funcs = f"""\
static PyObject *
{iter_t}_anext_blocking({iter_t} *it, PyObject *Py_UNUSED(ignored))
{{
    /* The sync producer step, run in a thread executor by __anext__. A NULL
       with no exception set means the producer drained, so raise
       StopAsyncIteration to end `async for`. */
    PyObject *blk = {iter_t}_next(it);
    if (!blk && !PyErr_Occurred())
        PyErr_SetNone(PyExc_StopAsyncIteration);
    return blk;
}}

static PyMethodDef {iter_t}_methods[] = {{
    {{"_anext_blocking", (PyCFunction){iter_t}_anext_blocking, METH_NOARGS,
     NULL}},
    {{NULL, NULL, 0, NULL}}
}};

static PyObject *
{iter_t}_aiter({iter_t} *it)
{{
    Py_INCREF(it);
    return (PyObject *)it;
}}

static PyObject *
{iter_t}_anext({iter_t} *it)
{{
    /* Run the blocking producer step in the running loop's default executor;
       the returned Future is the awaitable __anext__ yields. */
    PyObject *asyncio = PyImport_ImportModule("asyncio");
    if (!asyncio)
        return NULL;
    PyObject *loop = PyObject_CallMethod(asyncio, "get_running_loop", NULL);
    Py_DECREF(asyncio);
    if (!loop)
        return NULL;
    PyObject *fn = PyObject_GetAttrString((PyObject *)it, "_anext_blocking");
    if (!fn) {{
        Py_DECREF(loop);
        return NULL;
    }}
    PyObject *fut = PyObject_CallMethod(loop, "run_in_executor", "OO",
                                        Py_None, fn);
    Py_DECREF(loop);
    Py_DECREF(fn);
    return fut;
}}

static PyAsyncMethods {iter_t}_as_async = {{
    .am_aiter  = (unaryfunc){iter_t}_aiter,
    .am_anext  = (unaryfunc){iter_t}_anext,
}};

"""
        async_iter_type_lines = (
            f"    .tp_methods   = {iter_t}_methods,\n"
            f"    .tp_as_async  = &{iter_t}_as_async,\n"
        )
        async_obj_funcs = f"""\
static PyObject *
{ComponentW}_aiter({obj_t} *self)
{{
    /* async for blk in obj: an async iterator over the default block. */
    return {ComponentW}_getiter(self);
}}

static PyAsyncMethods {ComponentW}_as_async = {{
    .am_aiter  = (unaryfunc){ComponentW}_aiter,
}};

"""
        stream_tp_async = f"\n    .tp_as_async  = &{ComponentW}_as_async,"

    # gh-3172: which method the iterator drives, when a flag chooses.
    alt_field = (
        "    const char *read;    /* the method this iterator drives */\n"
        if alt
        else ""
    )
    alt_read = "it->read" if alt else f'"{name}"'
    alt_param = ",\n                       const char *read" if alt else ""
    alt_init = "    it->read = read;\n" if alt else ""
    alt_default = f', "{name}"' if alt else ""

    kws = ["block", *(["count", "on_block"] if hooks else [])]
    kwlist = ", ".join(f'"{k}"' for k in [*kws, *([fname] if alt else [])])
    fmt = "|n" + ("OO" if hooks else "") + ("p" if alt else "")
    addrs = (
        "&block"
        + (", &count_obj, &on_block" if hooks else "")
        + (", &_flag" if alt else "")
    )
    parse = (
        f"    static char *kwlist[] = {{{kwlist}, NULL}};\n"
        f"    Py_ssize_t block = {block};\n"
        + (
            "    PyObject *count_obj = Py_None;\n"
            "    PyObject *on_block = Py_None;\n"
            if hooks
            else ""
        )
        + ("    int _flag = 0;\n" if alt else "")
        + f'    if (!PyArg_ParseTupleAndKeywords(args, kwds, "{fmt}", kwlist,\n'
        f"                                     {addrs}))\n"
        "        return NULL;\n"
        # gh-3172: 0 read an empty block, which is how a drained producer
        # ends, so a full source looked empty.
        "    if (block <= 0) {\n"
        '        PyErr_SetString(PyExc_ValueError, "block must be > 0");\n'
        "        return NULL;\n"
        "    }\n"
        + (
            "    Py_ssize_t count = -1;\n"
            "    if (count_obj != Py_None) {\n"
            "        count = PyNumber_AsSsize_t(count_obj,"
            " PyExc_OverflowError);\n"
            "        if (count == -1 && PyErr_Occurred())\n"
            "            return NULL;\n"
            "    }\n"
            "    if (on_block != Py_None && !PyCallable_Check(on_block)) {\n"
            "        PyErr_SetString(PyExc_TypeError,"
            ' "on_block must be callable");\n'
            "        return NULL;\n"
            "    }\n"
            if hooks
            else ""
        )
        + f"    return {ComponentW}_make_iter(\n"
        + (
            "        self, block, count, on_block == Py_None ? NULL : on_block"
            if hooks
            else "        self, block, -1, NULL"
        )
        + (f',\n        _flag ? "{alt}" : "{name}"' if alt else "")
        + ");\n"
    )

    stream_iter_block = f"""\
/* ---- Block iterator: stream() / __iter__ --------------- */
{C.stream_value_check(default_block)}
typedef struct {{
    PyObject_HEAD
    PyObject *src;       /* the {Component} instance (holds a reference) */
    PyObject *on_block;  /* post-yield hook, or NULL */
    PyObject *prev;      /* last block, held for the post-yield hook */
    Py_ssize_t block;    /* producer argument (block / sample count) */
    Py_ssize_t count;    /* block cap, or -1 when unbounded */
    Py_ssize_t emitted;  /* blocks yielded so far */
{alt_field}}} {iter_t};

static PyTypeObject {iter_ty};

static void
{iter_t}_dealloc({iter_t} *it)
{{
    Py_XDECREF(it->src);
    Py_XDECREF(it->on_block);
    Py_XDECREF(it->prev);
    Py_TYPE(it)->tp_free((PyObject *)it);
}}

static PyObject *
{iter_t}_next({iter_t} *it)
{{
    /* Fire on_block AFTER the consumer processed the previous block, so a
       pacing hook can account for the consumer's own time. */
    if (it->on_block && it->prev) {{
        PyObject *r = PyObject_CallFunctionObjArgs(it->on_block,
                                                   it->prev, NULL);
        Py_CLEAR(it->prev);
        if (!r)
            return NULL;
        Py_DECREF(r);
    }}
    if (it->count >= 0 && it->emitted >= it->count)
        return NULL;
    PyObject *blk = PyObject_CallMethod(it->src, {alt_read}, "n", it->block);
    if (!blk)
        return NULL;
    Py_ssize_t n = PySequence_Size(blk);
    if (n < 0) {{
        Py_DECREF(blk);
        return NULL;
    }}
    if (n == 0) {{          /* producer drained — stop iteration */
        Py_DECREF(blk);
        return NULL;
    }}
    it->emitted++;
    if (it->on_block) {{
        Py_INCREF(blk);
        it->prev = blk;
    }}
    return blk;
}}

{async_iter_funcs}static PyTypeObject {iter_ty} = {{
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name      = "<<module_tp>>.{iter_t}",
    .tp_basicsize = sizeof({iter_t}),
    .tp_dealloc   = (destructor){iter_t}_dealloc,
    .tp_flags     = Py_TPFLAGS_DEFAULT,
    .tp_doc       = "Block iterator over {Component}.",
    .tp_iter      = PyObject_SelfIter,
    .tp_iternext  = (iternextfunc){iter_t}_next,
{async_iter_type_lines}}};

static PyObject *
{ComponentW}_make_iter({obj_t} *self, Py_ssize_t block,
                       Py_ssize_t count, PyObject *on_block{alt_param})
{{
    /* tp_alloc zeroes the object: a field added to the iterator and not
       named below starts empty, not as garbage (gh-2292). */
    {iter_t} *it = ({iter_t} *){iter_ty}.tp_alloc(&{iter_ty}, 0);
    if (!it)
        return NULL;
    Py_INCREF(self);
    it->src = (PyObject *)self;
    Py_XINCREF(on_block);
    it->on_block = on_block;
    it->prev = NULL;
    it->block = block;
    it->count = count;
    it->emitted = 0;
{alt_init}    return (PyObject *)it;
}}

static PyObject *
{ComponentW}_stream({obj_t} *self, PyObject *args, PyObject *kwds)
{{
{parse}}}

static PyObject *
{ComponentW}_getiter({obj_t} *self)
{{
    return {ComponentW}_make_iter(self, {block}, -1, NULL{alt_default});
}}

{async_obj_funcs}"""

    # gh-3172: a constant's name means nothing in Python, so a signature
    # elides it, as the stub does.
    sig = (
        f"stream(block={pyi_block}"
        + (", *, count=None, on_block=None" if hooks else "")
        + (f", {fname}=False" if alt else "")
        + ") -> iterator."
    )
    authored = authored_doc_lines(doc) if doc.strip() else []
    stream_def_entry = (
        f'    {{"stream", (PyCFunction)(void *){ComponentW}_stream,\n'
        f"     METH_VARARGS | METH_KEYWORDS,\n"
        + (
            f"     {_build_ml_doc([sig, '', *authored])}}},\n"
            if authored
            else f'     "{sig}\\n"\n'
        )
        + (
            ""
            if authored
            else (
                '     "Yield output blocks; on_block(b) fires after each block'
                ' is consumed."},\n'
                if hooks
                else '     "Yield output blocks."},\n'
            )
        )
    )

    stream_tp_iter = (
        f"\n    .tp_iter      = (getiterfunc){ComponentW}_getiter,"
    )

    stream_type_ready = (
        f"\n\n    if (PyType_Ready(&{iter_ty}) < 0)\n        return NULL;"
    )

    # Module aggregator form (gh-203): the multi-object PyInit_<module> joins
    # one-line `PyType_Ready(...) return NULL;` checks per object, so the iter
    # type's readiness check matches that single-line shape rather than the
    # standalone two-line `stream_type_ready`.
    stream_module_ready = f"    if (PyType_Ready(&{iter_ty}) < 0) return NULL;"

    pyi_stream_typing = ", Callable, Iterator" if hooks else ", Iterator"
    pyi_async_methods = ""
    if async_stream:
        pyi_stream_typing = ", AsyncIterator" + pyi_stream_typing
        pyi_async_methods = (
            f"\n    def __aiter__(self) -> AsyncIterator[{nd}]:\n"
            + "        "
            + docstring_literal(
                "Async-iterate output blocks (default block size).\n"
                "\n"
                "        ``stream(...)`` is also an async iterator, so\n"
                "        ``async for blk in obj.stream(n): ...`` works too — each\n"
                "        producer step runs in the running loop's default"
                " executor.\n"
                "        "
            )
            + "\n"
        )

    pyi_stream_methods = (
        f"\n    def stream(\n"
        f"        self,\n"
        f"        block: int = {pyi_block},\n"
        + (
            f"        *,\n"
            f"        count: int | None = None,\n"
            f"        on_block: Callable[[{nd}], None] | None = None,\n"
            if hooks
            else ""
        )
        + (f"        {fname}: bool = False,\n" if alt else "")
        + f"    ) -> Iterator[{nd}]:\n"
        + (
            "\n".join(authored_docstring(authored, 8))
            if authored
            else "        "
            + docstring_literal(
                f"Yield output blocks, driving ``{name}`` block by block.\n"
                "\n"
                f"        Parameters\n"
                f"        ----------\n"
                f"        block : int\n"
                f"            Producer argument for each step (block / sample count).\n"
                + (
                    "        count : int or None\n"
                    "            Stop after this many blocks; ``None`` streams until the\n"
                    "            producer drains (or forever, for an inexhaustible"
                    " source).\n"
                    "        on_block : callable or None\n"
                    "            Invoked as ``on_block(block)`` after each block is\n"
                    "            yielded and consumed — the seam for pacing,"
                    " back-pressure,\n"
                    "            progress, or tee-to-sink.\n"
                    if hooks
                    else ""
                )
                + (
                    f"        {fname} : bool\n"
                    f"            Read through ``{alt}`` instead of ``{name}``.\n"
                    if alt
                    else ""
                )
                + f"\n"
                f"        Yields\n"
                f"        ------\n"
                f"        {nd}\n"
                f"            One output block per iteration.\n"
                "        "
            )
        )
        + "\n"
        "\n"
        f"    def __iter__(self) -> Iterator[{nd}]:\n"
        "        "
        + docstring_literal(
            "Iterate output blocks using the default block size."
        )
        + f"\n{pyi_async_methods}"
    )

    return {
        "stream_iter_block": stream_iter_block,
        "stream_def_entry": stream_def_entry,
        "stream_tp_iter": stream_tp_iter,
        "stream_tp_async": stream_tp_async,
        "stream_type_ready": stream_type_ready,
        "stream_module_ready": stream_module_ready,
        "pyi_stream_typing": pyi_stream_typing,
        "pyi_stream_methods": pyi_stream_methods,
    }
