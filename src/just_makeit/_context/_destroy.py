"""_destroy — context builder for the ``[<comp>.destroy]`` table.

Two gaps, one table (gh-541 + gh-544).

**gh-541 (data integrity).** An object's destructor was hardwired ``void``, so
a teardown that is part of the *work* — a writer patching a header field and
appending a trailing metadata block after the last sample — had no channel to
report failure. Worse, the generated ``__exit__`` ended in an unconditional
``Py_RETURN_NONE``, so the idiomatic ::

    with Writer(path) as w:
        w.write(x)

silently produced a corrupt file when the close failed. The workaround was to
hand-write ``close()`` and ``__exit__`` into the sacred binding fragment, which
fails *silently* if a regeneration ever drops it — the exact failure mode jm's
declarative slots exist to remove.

**gh-544 (naming).** The Python method was hardcoded ``destroy()``. A type
whose established public API is ``close()`` — anything constructed on a path,
where users expect the file-like vocabulary — had to hand-write ~20 lines per
type, each a place to get the ``self->handle = NULL`` wrong and double free.

The two overlap in implementation but not in need, so they are declared
together and rendered together::

    [wfm_writer.destroy]
    name          = "close"
    aliases       = ["destroy"]
    returns       = "int"
    error         = "OSError"
    error_message = "failed to finalise the capture"

Propagation matrix — the whole point of gh-541:

===================  =========================================================
Path                 On non-zero rc
===================  =========================================================
``close()``          set the exception, ``return NULL``
``__exit__``         set the exception, ``return NULL`` (the ``with`` raises);
                     with one already under way, note it on that (gh-3206)
``tp_dealloc``       **swallow** — a deallocator has no exception context
===================  =========================================================

The ``tp_dealloc`` swallow is deliberate and is not a gap: CPython calls
``tp_dealloc`` during refcount collapse, where there is no caller to raise to
and an in-flight exception must not be clobbered. Discarding the status there
is the only correct choice; the generated C says so in a comment.

Relationship to `_diagnostics.make_errors_ctx`: that builder is this one's
constructor-side sibling (gh-482/gh-514), translating a ``create()`` NULL into
a declared exception. This one translates a non-zero destructor status the same
way and shares its `_c_string_literal` message wrapper rather than growing a
peer copy of it.

Unlike ``create_error``, this table *does* change the sacred core signature:
``returns = "int"`` makes it ``int <comp>_destroy(<comp>_state_t *state)`` in
both ``_core.h`` and ``_core.c``. There is no way around that — a status has to
come from somewhere — so the slots cover the sacred templates too, and
``jm apply`` patches an already-scaffolded project's pair in place.
"""

from __future__ import annotations

import re

from .. import _config as C
from .. import _inflight
from .._docstring import verbatim_block
from .._gluedoc import glue_methods
from ._diagnostics import (
    ERRNO_LOCAL,
    _c_string_literal,
    errno_call_c,
    errno_note,
    errno_raise_c,
    saves_errno,
)
from ._parse import _build_ml_doc
from .._report import Refusal
from .._keys import truthy

# A method name is interpolated straight into a C string literal *and* into
# Python stub source, so it is held to the Python identifier grammar.
_PY_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Message used when `returns = "int"` is declared without an `error_message`.
_DEFAULT_MSG = "{component}_destroy reported failure"

# Category used when `returns = "int"` is declared without an `error`. Matches
# the undeclared-create_error spirit: a generic runtime failure, not a guess at
# something more specific.
_DEFAULT_CATEGORY = "RuntimeError"

#: The binding-side field a lending object's teardown parks its state in, for
#: ``tp_dealloc`` to free (gh-2187). Named once: the struct, the teardown and
#: the dealloc spell it here, and `_docsync`'s ``deferred-free`` marker and
#: `_object.jm_owned_functions` read a fragment for it.
PARK_FIELD = "_jm_parked"


def c_fn(csym: str, spec: dict, create_fn: str = "") -> str:
    """The C function the binding calls to DESTROY the object.

    gh-1323. `create_fn` names the C jm calls to construct, and until now
    nothing named its counterpart -- the dealloc path emitted
    ``<comp>_destroy`` regardless of who created the thing. One declaration,
    one direction, and the two halves of an object's lifetime decided by
    different things.

    That is not a naming inconvenience. doppler's ring `create` builds a
    double-mapped region (``memfd_create`` plus two ``mmap``s of the same
    pages) and its destroyer unmaps it; jm's scaffolded counterpart is
    ``free(state)`` on a pointer that was never ``malloc``'d, with the mapping
    never released. Under `header_only` the author hits the compiler first
    (``implicit declaration of 'f32_buffer_destroy'``), which is the GOOD case
    -- an ordinary component gets the ``free()`` version scaffolded into
    ``_core.c``, so it builds, links, and is wrong at runtime.

    Resolution order, so the pair comes from ONE place wherever possible:

    1. an explicit ``fn`` in the ``[<comp>.destroy]`` table;
    2. **derived from `create_fn`** when that ends in ``_create`` --
       ``dp_f32_create`` implies ``dp_f32_destroy``, which is what a reader
       expects and what every C API this binds actually does;
    3. ``<comp>_destroy``, the historical name, when there is no `create_fn`.

    Deriving rather than defaulting is the point: an author who names the
    constructor has already said which C API owns this object, and making them
    say it twice is how the two drift apart.

    Examples
    --------
    >>> c_fn("f32_buffer", {}, "dp_f32_create")
    'dp_f32_destroy'
    >>> c_fn("f32_buffer", {"fn": "dp_f32_release"}, "dp_f32_create")
    'dp_f32_release'
    >>> c_fn("engine", {}, "")
    'engine_destroy'
    >>> c_fn("engine", {}, "spawn_engine")   # not <prefix>_create
    'engine_destroy'
    """
    declared = str(spec.get("fn") or "")
    if declared:
        return declared
    if create_fn.endswith("_create"):
        return create_fn[: -len("_create")] + "_destroy"
    return f"{csym}_destroy"


def validate_destroy_spec(
    component: str, spec: dict, methods: list[dict] | None = None
) -> None:
    """Reject an ill-formed ``[<comp>.destroy]`` table at generation time.

    Every check here exists because the alternative is a *silent* wrong
    result: a mistyped exception name reaches the user's compiler as an
    undeclared ``PyExc_Foo`` identifier rather than a jm diagnostic, and an
    ``error`` declared without ``returns = "int"`` is simply inert — this
    repository has shipped four separate bugs of exactly that second shape, so
    inert keys are refused rather than ignored.

    Parameters
    ----------
    component : str
        Component id, named in every message so a multi-object manifest points
        at the offending section.
    spec : dict
        The raw table. Empty/None is always valid (the undeclared default).
    methods : list of dict, optional
        The component's declared methods, so ``exit`` can be checked against
        them. ``None`` means "the caller has no method list here" and skips
        only that one check — every other check still runs.

    Raises
    ------
    ValueError
        On an unknown key, a bad ``returns``, a non-identifier ``name`` or
        alias, an ``error`` outside `_config.ERROR_CATEGORIES`, an
        ``error``/``error_message`` paired with a non-``int`` ``returns``, or
        an ``exit`` that is not a declared method distinct from the teardown.

    Examples
    --------
    >>> validate_destroy_spec("w", {})
    >>> validate_destroy_spec("w", {"returns": "int", "error": "OSError"})
    >>> try:
    ...     validate_destroy_spec("w", {"error": "OSError"})
    ... except ValueError as e:
    ...     print(str(e)[:43])
    object 'w': [w.destroy] error/error_message
    >>> validate_destroy_spec("c", {"exit": "close"}, [{"name": "close"}])
    >>> try:
    ...     validate_destroy_spec("c", {"exit": "flush"}, [{"name": "close"}])
    ... except ValueError as e:
    ...     print(str(e)[:52])
    object 'c': [c.destroy] exit 'flush' is not a declar
    >>> try:
    ...     validate_destroy_spec("c", {"exit": "destroy"})
    ... except ValueError as e:
    ...     print(str(e)[:50])
    object 'c': [c.destroy] exit 'destroy' names the t
    """
    from .. import _config as C

    if not spec:
        return

    # gh-1323: `fn` names the C destructor, the counterpart of the object's
    # `create_fn`. Without it the dealloc path emitted `<comp>_destroy`
    # whoever built the thing, so a custom creator was paired with a
    # destroyer it never agreed to.
    known = {
        "name",
        "aliases",
        "returns",
        "error",
        "error_message",
        "error_errno",
        "error_filename",
        "exit",
        "fn",
        "wake",
    }
    unknown = sorted(set(spec) - known)
    if unknown:
        raise ValueError(
            f"object '{component}': [{component}.destroy] has unknown "
            f"key(s) {', '.join(unknown)}. "
            f"Supported: {', '.join(sorted(known))}."
        )

    returns = spec.get("returns", "") or ""
    exit_named = spec.get("exit") or ""
    if returns not in C.DESTROY_RETURNS:
        raise ValueError(
            f"object '{component}': [{component}.destroy] returns "
            f"'{returns}' is not supported. Use \"int\" (non-zero raises) "
            f'or omit it for the default "void".'
        )

    name = spec.get("name") or "destroy"
    if not _PY_IDENT.match(name):
        raise ValueError(
            f"object '{component}': [{component}.destroy] name '{name}' "
            f"is not a valid Python identifier."
        )
    for alias in spec.get("aliases", []):
        if not _PY_IDENT.match(alias):
            raise ValueError(
                f"object '{component}': [{component}.destroy] alias "
                f"'{alias}' is not a valid Python identifier."
            )

    # gh-514 did exactly this for a handle's create_error; same list, same
    # reason — PyExc_<name> is emitted verbatim into C.
    category = spec.get("error", "")
    if category and category not in C.ERROR_CATEGORIES:
        supported = ", ".join(sorted(C.ERROR_CATEGORIES))
        raise ValueError(
            f"object '{component}': [{component}.destroy] error "
            f"'{category}' is not a supported exception name. "
            f"Supported: {supported}."
        )

    if returns != "int" and (category or spec.get("error_message")):
        raise ValueError(
            f"object '{component}': [{component}.destroy] "
            f'error/error_message require returns = "int" — without a '
            f"status to test they would never be raised."
        )
    # gh-3208: `errno` is an OSError's. With `exit`, an unstated class is the
    # finalizer's, so it is asked only where the methods are at hand.
    if spec.get("error_filename") and not (
        saves_errno(spec) or (exit_named and "error_errno" not in spec)
    ):
        raise Refusal(
            f"object '{component}': [{component}.destroy] error_filename "
            "needs error_errno = true: an OSError takes a filename only "
            "beside a number."
        )
    if saves_errno(spec):
        if returns != "int":
            raise Refusal(
                f"object '{component}': [{component}.destroy] error_errno "
                'requires returns = "int": without a status to test, nothing '
                "is raised to carry it."
            )
        finalizer = next(
            (m for m in methods or [] if m.get("name") == exit_named), {}
        )
        known_class = category or not exit_named or methods is not None
        if known_class and _inherited_error(spec, finalizer)[0] != "OSError":
            raise Refusal(
                f"object '{component}': [{component}.destroy] error_errno "
                'needs error = "OSError": no other exception carries errno.'
            )

    # gh-805 §H: `exit` names a DECLARED method, not a C symbol. Checked here
    # rather than left to the compiler because the failure it prevents is not
    # a link error: a typo'd name that happens to match nothing would fall
    # back to the destroy body and produce a binding whose __exit__ frees
    # while both its doc faces say it finalizes — the silent-wrong shape.
    exit_name = spec.get("exit") or ""
    if exit_name and not _PY_IDENT.match(exit_name):
        raise ValueError(
            f"object '{component}': [{component}.destroy] exit "
            f"'{exit_name}' is not a valid Python identifier."
        )
    if exit_name and exit_name in destroy_py_names(spec):
        raise ValueError(
            f"object '{component}': [{component}.destroy] exit "
            f"'{exit_name}' names the teardown itself, which is what "
            f"__exit__ already calls. Point it at a separate finalizing "
            f"method — the key exists to split finalize from free."
        )
    if exit_name and methods is not None:
        declared = [m.get("name", "") for m in methods]
        if exit_name not in declared:
            known_names = ", ".join(sorted(n for n in declared if n)) or "none"
            raise ValueError(
                f"object '{component}': [{component}.destroy] exit "
                f"'{exit_name}' is not a declared method. "
                f"Declared: {known_names}."
            )


def destroy_py_names(spec: dict) -> list[str]:
    """Python names bound to the teardown function, in emission order.

    ``name`` first, then each alias, de-duplicated: a PyMethodDef table with a
    repeated key is a real bug (the second entry is unreachable), and
    ``aliases = ["destroy"]`` alongside the default ``name`` is the natural
    way to write "keep the standard name too".

    Examples
    --------
    >>> destroy_py_names({})
    ['destroy']
    >>> destroy_py_names({"name": "close", "aliases": ["destroy", "close"]})
    ['close', 'destroy']
    """
    out = [spec.get("name") or "destroy"]
    for alias in spec.get("aliases", []):
        if alias not in out:
            out.append(alias)
    return out


def _inherited_error(spec: dict, exit_method: dict) -> tuple[str, str]:
    """``(category, message)`` for the teardown, inherited when unstated.

    gh-805 §H review. Once ``exit`` splits the two calls apart they describe
    **one condition** reached by two routes — the finalizer's verdict is
    latched, and the destructor reports the same hole on the GC path. Left to
    the ordinary defaults, the minimal adoption (``exit`` alone) rendered a
    *different exception class and a different sentence* for that one
    condition: ``ValueError: the capture has a hole`` from ``__exit__`` and
    ``RuntimeError: <comp>_destroy reported failure`` from collection. Not a
    drift risk — the out-of-the-box result.

    So each unstated key is inherited from the named finalizer, on its own
    (gh-864): declaring ``error`` alone keeps the finalizer's
    ``error_message``, and declaring ``error_message`` alone keeps its
    ``error``. The message describes the *condition* ("the capture has a
    hole"), not the exception class, so it stays accurate under a category
    the author chose. This first shipped as a pair, so as not to pin one
    declaration's message under another's category — and that left no
    setting where every surface was right: declaring ``error`` to correct
    the stub silently dropped the message, which is the entire content of
    the diagnostic gh-541 exists to preserve. A declared key is always the
    author's, so saying something different on purpose stays possible.

    doppler maintains this identity **by hand today** — the same
    180-character ``error_message`` copied verbatim into the ``close`` method
    and the ``destroy`` table — which is the duplication this key removes
    everywhere else.
    """
    return (
        spec.get("error") or exit_method.get("error") or _DEFAULT_CATEGORY,
        spec.get("error_message") or exit_method.get("error_message") or "",
    )


def _inherited_errno(spec: dict, exit_method: dict) -> dict:
    """The teardown's ``error_errno`` / ``error_filename``, in force.

    gh-3208. Inherited from the ``exit`` finalizer per key, as
    `_inherited_error` inherits the class and text: the two calls report one
    condition. Nothing is in force under a class that is not ``OSError``, so
    a teardown that declares its own class does not inherit a number it
    cannot carry.

    Examples
    --------
    >>> close = {"error": "OSError", "error_errno": True,
    ...          "error_filename": "path"}
    >>> _inherited_errno({"returns": "int"}, close)
    {'error_errno': True, 'error_filename': 'path'}
    >>> _inherited_errno({"error": "RuntimeError"}, close)
    {}
    >>> _inherited_errno({"error": "OSError", "error_errno": True}, {})
    {'error_errno': True}
    """
    if _inherited_error(spec, exit_method)[0] != "OSError":
        return {}
    on = spec if "error_errno" in spec else exit_method
    if not truthy(on.get("error_errno")):
        return {}
    named = spec if "error_filename" in spec else exit_method
    name = named.get("error_filename")
    return {"error_errno": True, **({"error_filename": name} if name else {})}


#: The local a waiting teardown holds the state in once ``self->handle`` is
#: NULL (gh-2272).
_TAKEN = "_jm_st"


def _take_and_wait(waits: bool) -> tuple[str, str]:
    """``(prologue, state_expr)`` for a teardown inside ``if (self->handle)``.

    gh-2272: an object with a GIL-free method must not free under a call
    still running it. The prologue NULLs ``self->handle`` FIRST -- so every
    method, a call starting now included, refuses through its existing
    guard -- then waits for the running ones with the GIL released, and the
    free reads the state from a local. Without a released method there is
    nothing to wait for, and the body is the one it always was.

    Examples
    --------
    >>> _take_and_wait(False)
    ('', 'self->handle')
    >>> pro, st = _take_and_wait(True)
    >>> st
    '_jm_st'
    >>> print(pro, end="")
    ... # doctest: +ELLIPSIS
            void *_jm_st = self->handle;
            self->handle = NULL;
    ...
            if (jm_inflight_wait(&self->_jm_inflight) < 0) {
                self->handle = _jm_st; return NULL;
            }
    """
    if not waits:
        return "", "self->handle"
    return (
        f"        void *{_TAKEN} = self->handle;\n"
        "        self->handle = NULL;\n"
        + _inflight.wait("self", f"self->handle = {_TAKEN}; return NULL;"),
        _TAKEN,
    )


def _teardown_body(
    component: str,
    spec: dict,
    exit_method: dict | None,
    dfn: str,
    waits: bool = False,
) -> str:
    """The shared ``close()``/``__exit__`` body.

    One string for both paths on purpose: the explicit method and the context
    manager must agree about whether a failed teardown raises, and gh-541 is
    precisely the bug where they did not.

    When ``exit`` redirects ``__exit__`` (gh-805 §H) the two are no longer one
    string — but they are still one *condition*, so an unstated
    ``error``/``error_message`` is inherited from the finalizer rather than
    falling back to the generic default. See `_inherited_error`.
    """
    if spec.get("returns") != "int":
        if waits:
            prologue, st = _take_and_wait(True)
            return (
                "    if (self->handle) {\n"
                f"{prologue}"
                f"        {dfn}({st});\n"
                "    }\n"
                "    Py_RETURN_NONE;\n"
            )
        return (
            "    if (self->handle) {\n"
            f"        {dfn}(self->handle);\n"
            "        self->handle = NULL;\n"
            "    }\n"
            "    Py_RETURN_NONE;\n"
        )
    if exit_method:
        category, _inherited_msg = _inherited_error(spec, exit_method)
        message = _inherited_msg or _DEFAULT_MSG.format(component=component)
        return _teardown_int_body(
            category,
            message,
            dfn,
            waits,
            errno=_inherited_errno(spec, exit_method),
            declared=_inherited_msg,
        )
    category = spec.get("error") or _DEFAULT_CATEGORY
    message = spec.get("error_message") or _DEFAULT_MSG.format(
        component=component
    )
    return _teardown_int_body(
        category,
        message,
        dfn,
        waits,
        errno=_inherited_errno(spec, {}),
        declared=spec.get("error_message") or "",
    )


def _lent_phrase(lends: "bool | str") -> "tuple[str, str]":
    """What a lending object's teardown comments say was lent (gh-2346).

    ``(park, dealloc)``: the subject of `_park_body`'s comment and of the
    deallocator's. `_borrow.lends` answers ``"capsule"`` for an object that
    lends only its pointer, which has no views to speak of.

    >>> _lent_phrase(True)[0]
    'the views this object lent point'
    >>> _lent_phrase("capsule")[1]
    'the capsule this object lent; it is'
    """
    if lends == "capsule":
        return (
            "the capsule this object lent points",
            "the capsule this object lent; it is",
        )
    return (
        "the views this object lent point",
        "the views this object lent; they are",
    )


def _park_body(
    wake_call: str, lent: str = "the views this object lent point"
) -> str:
    """The teardown of an object that lends views (gh-2187).

    Not a free: every view the object handed out points into the state and
    pins the object, not the state, so freeing here left them dangling, and
    a GIL-free call still running on another thread freed under its feet.
    The state moves to ``_jm_parked`` and ``tp_dealloc`` frees it, which
    runs only once the last view and in-flight call have let go of self.
    With the handle NULL, every method refuses through its existing guard.
    *wake_call*, when declared, first ends a blocking call that would
    otherwise wait on the parked state for ever.

    *lent* names what points into the state, for the comment: the views
    (gh-2187) by default, or the capsule an object lends its pointer through
    (gh-2346), which `_lent_phrase` picks from `_borrow.lends`.

    Examples
    --------
    >>> print(_park_body(""), end="")
    ... # doctest: +ELLIPSIS
        if (self->handle) {
    ...
            self->_jm_parked = self->handle;
            self->handle = NULL;
        }
        Py_RETURN_NONE;
    """
    return (
        "    if (self->handle) {\n"
        f"{wake_call}"
        f"        /* gh-2187: {lent} into the\n"
        "           state; the free waits for tp_dealloc, and every method\n"
        "           refuses from here on. */\n"
        f"        self->{PARK_FIELD} = self->handle;\n"
        "        self->handle = NULL;\n"
        "    }\n"
        "    Py_RETURN_NONE;\n"
    )


def _teardown_int_body(
    category: str,
    message: str,
    dfn: str,
    waits: bool = False,
    *,
    errno: dict,
    declared: str,
) -> str:
    """The fallible teardown block, once — inherited and declared alike.

    Extracted so the gh-805 §H inheritance path and the ordinary declared
    path cannot render the destructor differently. Two copies of this block
    differing only in where their strings came from is precisely the shape
    this whole key is removing.

    gh-3208: *errno* is `_inherited_errno`'s, and *declared* the text the
    manifest gave, or ``""`` where *message* is jm's own default.
    """

    def _call(st: str) -> str:
        line = f"        int rc = {dfn}({st});\n"
        if not errno:
            return line
        return f"        int {ERRNO_LOCAL};\n" + errno_call_c(line, " " * 8)

    if waits:
        prologue, st = _take_and_wait(True)
        call = (
            f"{prologue}"
            f"{_call(st)}"
            "        /* gh-541: the handle is already clear, so a second\n"
            "           call is a no-op rather than a double free. */\n"
        )
    else:
        call = (
            f"{_call('self->handle')}"
            "        /* gh-541: clear the handle before reporting, so a second\n"
            "           call is a no-op rather than a double free — the state is\n"
            "           released whatever the status says. */\n"
            "        self->handle = NULL;\n"
        )
    return (
        "    if (self->handle) {\n"
        f"{call}"
        "        if (rc != 0) {\n"
        + errno_raise_c(
            errno,
            pad=12,
            message=declared,
            filename=bool(errno.get("error_filename")),
        )
        + f"            PyErr_SetString(PyExc_{category},\n"
        f"{_c_string_literal(message, 28)});\n"
        "            return NULL;\n"
        "        }\n"
        "    }\n"
        "    Py_RETURN_NONE;\n"
    )


#: The label a fallible ``__exit__`` leaves through once its close failed.
_EXIT_FAILED = "_jm_close_failed"

#: What follows that label (gh-3206): the close's exception is set, and the
#: ``with`` statement passed the body's, if it raised one, as ``args[1]``.
#: Raising here would replace that one: the caller's ``except KeyError``
#: stops matching, and a Ctrl-C arrives as an ``OSError``. So the failure
#: becomes a note on it, and ``__exit__`` returns None, which lets it go on.
#: ``add_note`` is Python 3.11's (PEP 678); on an older one the call fails and
#: only the body's exception is reported. Inline rather than a helper, so a
#: kept module fragment receives it with the function that uses it.
_EXIT_FAILED_C = f"""\
{_EXIT_FAILED}:
    /* gh-3206: the close failed and its exception is set. If the body
       of the `with` raised first, that exception goes on and carries
       this one as a note (Python 3.11 and later). */
    {{
        PyObject *_exc
            = PyTuple_GET_SIZE(args) > 1 ? PyTuple_GET_ITEM(args, 1) : Py_None;
        if (_exc == Py_None)
            return NULL;
        PyObject *_t, *_e, *_tb;
        PyErr_Fetch(&_t, &_e, &_tb);
        PyErr_NormalizeException(&_t, &_e, &_tb);
        PyObject *_note = PyUnicode_FromFormat(
            "closing it also failed: %s: %S",
            ((PyTypeObject *)_t)->tp_name, _e);
        PyObject *_r = _note
            ? PyObject_CallMethod(_exc, "add_note", "O", _note) : NULL;
        Py_XDECREF(_r);
        Py_XDECREF(_note);
        Py_XDECREF(_t);
        Py_XDECREF(_e);
        Py_XDECREF(_tb);
        PyErr_Clear();
        Py_RETURN_NONE;
    }}
"""


def _keep_first(body: str, test: str) -> str:
    """*body*, a fallible teardown, as ``__exit__`` runs it (gh-3206).

    Every ``return NULL`` under *test*, the failure check, becomes a jump to
    `_EXIT_FAILED_C`. Those ahead of it stay: an interrupted wait for a
    running call (gh-2272) did not close the object, and it raises.

    Derived from the explicit close's text rather than rendered beside it, so
    the two cannot disagree about what a failure is (gh-541).

    Examples
    --------
    >>> b = ("    if (rc != 0) {\\n        return NULL;\\n    }\\n"
    ...      "    Py_RETURN_NONE;\\n")
    >>> print("\\n".join(_keep_first(b, "if (rc != 0)").splitlines()[:5]))
        if (rc != 0) {
            goto _jm_close_failed;
        }
        Py_RETURN_NONE;
    _jm_close_failed:
    """
    head, found, tail = body.partition(test)
    assert found and "return NULL;" in tail, body
    return (
        head
        + found
        + tail.replace("return NULL;", f"goto {_EXIT_FAILED};")
        + _EXIT_FAILED_C
    )


def _exit_raise(
    component: str, spec: dict, exit_method: dict
) -> "tuple[str, str] | None":
    """``(category, message)`` ``__exit__`` raises, or ``None`` (gh-869).

    Read from exactly where the *body* reads it, because that is the whole
    content of the bug: ``__exit__`` documented no ``Raises`` at all over a
    body emitting ``PyErr_Format(PyExc_ValueError, ...)``, so both doc faces
    agreed there was no exception and a face-parity gate reported parity.

    The two routes are genuinely different sources, and the split is
    `_exit_body`'s, not this function's:

    - with ``exit``, ``__exit__`` calls the **finalizer's** C symbol, so the
      raise is the finalizer's own declaration;
    - without it, ``__exit__`` *is* the teardown body, so the raise is the
      ``[<comp>.destroy]`` table's — the same pair `destroy` documents.

    Only ``status_return`` promotes the finalizer's return to a raise here,
    mirroring `_exit_body`'s test. An ``error_negative`` finalizer's int is a
    *value*; ``__exit__`` discards it through a ``(void)`` cast and raises
    nothing, so documenting an exception there would be the same defect
    pointing the other way.

    Examples
    --------
    >>> _exit_raise("w", {"returns": "int"}, {}) is None
    False
    >>> _exit_raise("w", {}, {}) is None
    True
    >>> _exit_raise("w", {"returns": "int", "exit": "close"},
    ...             {"name": "close", "status_return": True,
    ...              "error": "OSError", "error_message": "hole"})
    ('OSError', 'hole')
    """
    if exit_method:
        if not truthy(exit_method.get("status_return")):
            return None
        return (
            exit_method.get("error") or "ValueError",
            exit_method.get("error_message")
            or f"{exit_method.get('name', '')} failed",
        )
    if spec.get("returns") != "int":
        return None
    return (
        spec.get("error") or _DEFAULT_CATEGORY,
        spec.get("error_message") or _DEFAULT_MSG.format(component=component),
    )


def _exit_body(
    component: str,
    method: dict,
    raise_pair,
    *,
    csym: str,
    properties: "list[dict] | None" = None,
) -> str:
    """``__exit__``'s body when ``exit`` names a finalizing method (gh-805 §H).

    Two differences from `_teardown_body`, and both are the point:

    - it calls the **finalizer**, not ``<comp>_destroy``;
    - it **leaves ``self->handle`` set**, so the object is still usable after
      the ``with`` block. That is the whole request: a capture's records and
      its drop verdict only become valid once the tail is drained, and the
      natural Python — run the block, then look at what you captured — was
      unreachable while ``__exit__`` freed.

    ``tp_dealloc`` still calls destroy and still discards the status (gh-541),
    so the memory is released exactly once, on the GC path, whether or not the
    ``with`` block ran.

    The failure test and the raise are the finalizer's own declared
    ``status_return`` / ``error`` / ``error_message`` — read from the method
    rather than re-declared, so the explicit ``cap.close()`` call and the
    implicit one at ``__exit__`` cannot disagree about whether a failed
    finalize raises. gh-541 is precisely the bug where they did.

    gh-869: *raise_pair* is that resolution, hoisted into `_exit_raise` so the
    rendered ``Raises`` section reads the pair this body raises rather than a
    second, separately-derived answer to the same question. ``None`` is the
    finalizer that cannot fail.
    """
    from ._diagnostics import _rc_raise_c

    method.get("name", "")
    c_fn = C.method_c_symbol(csym, method)

    # The handle guard is an early return rather than a wrapping `if`, so the
    # `_rc != 0` test lands at indent 4 — the shape `_rc_raise_c` renders its
    # block for. Re-indenting the shared emitter to suit this one caller would
    # have parameterised a difference instead of removing one.
    guard = (
        "    if (!self->handle)\n"
        "        Py_RETURN_NONE;\n"
        "    /* gh-805 §H: the handle deliberately SURVIVES this call —\n"
        "       finalize is not free, and the captured results only become\n"
        "       valid once it has run. The free stays in tp_dealloc. */\n"
    )

    if raise_pair is None:
        return (
            guard + f"    (void){c_fn}(self->handle);\n    Py_RETURN_NONE;\n"
        )

    from .. import _borrow
    from ._diagnostics import (
        WHY_C_ARG,
        WHY_DECL,
        append_why,
        method_why,
        method_why_arg,
        why_fn_c,
    )

    category, message = raise_pair
    # gh-2574: a finalizer declaring `why` is called with the pointer here
    # too, and raises the sentence as its explicit call does (gh-541).
    why = method_why(method)
    call = f"{c_fn}(self->handle)"
    asked = method_why_arg(method)
    if asked:
        call = append_why(call, c_fn, WHY_C_ARG)
    line = f"    int _rc = {call};\n"
    if saves_errno(method):
        line = f"    int {ERRNO_LOCAL};\n" + errno_call_c(line)
    return _keep_first(
        guard
        + (f"    {WHY_DECL}\n" if asked else "")
        + line
        + "    if (_rc != 0) {\n"
        + why_fn_c(method, "self->handle")
        # gh-2470: the finalizer's own rows, as its explicit call raises
        # them -- the two calls disagreeing about raising is gh-541. No
        # param is in scope here: the finalizer is called on the handle.
        + _borrow.status_switch_c(
            _borrow.status_rows(method),
            str(method.get("name", "")),
            _borrow.message_slots({}, csym, properties),
            why,
        )
        + errno_raise_c(
            method,
            why,
            message=str(method.get("error_message") or ""),
            filename=bool(method.get("error_filename")),
        )
        + _rc_raise_c(category, message, why=why)
        + "    }\n"
        "    Py_RETURN_NONE;\n",
        "if (_rc != 0)",
    )


def handle_teardown(dfn: str, *, fallible: bool) -> str:
    """``tp_dealloc``'s teardown of the handle: its guard and destroy call.

    The one emitter of every form jm renders -- the plain one, and under
    ``[<obj>.destroy] returns = "int"`` the status-discarding block (gh-541)
    -- so the kept-fragment reconcile can recognise jm's own teardown by
    asking for each, rather than guessing from what a line mentions
    (`_object.reconcile_dealloc`, gh-2918).

    >>> print(handle_teardown("p_destroy", fallible=False), end="")
        if (self->handle)
            p_destroy(self->handle);
    """
    if fallible:
        # gh-541: the one path that must NOT raise. Stated in the generated C
        # so a reader does not "fix" it into a leak of the status.
        return (
            "    if (self->handle) {\n"
            "        /* gh-541: tp_dealloc has no exception context — there\n"
            "           is no caller to raise to, and an in-flight exception\n"
            "           must not be clobbered. Discarding the status is the\n"
            "           only correct choice here; the explicit teardown and\n"
            "           __exit__ paths do report it. */\n"
            f"        (void){dfn}(self->handle);\n"
            "    }\n"
        )
    return f"    if (self->handle)\n        {dfn}(self->handle);\n"


def make_destroy_ctx(
    component: str,
    ComponentW: str,
    spec: "dict | None",
    methods: "list[dict] | None",
    class_name: str = "",
    create_fn: str = "",
    *,
    csym: str,
    lends: bool,
    releases: "bool | None" = None,
    properties: "list[dict] | None" = None,
) -> dict[str, str]:
    """Build every slot the destructor touches (gh-541 / gh-544).

    Parameters
    ----------
    component : str
        Lowercase component id — the C symbol prefix, e.g. ``wfm_writer``.
    ComponentW : str
        The wrapper prefix used for the static C functions, e.g. ``WriterObj``.
        The *C* function name never changes; only the Python bindings do.
    spec : dict, optional
        The ``[<comp>.destroy]`` table. ``None``/``{}`` reproduces the
        pre-gh-541 hardcoded text byte for byte, which is what makes these
        slots safe to introduce into templates every existing project renders.
    class_name : str, optional
        The declared ``class_name`` override, when the object has one. Names
        the Python class in the generated PROSE only — every C symbol keeps
        using *component* / *ComponentW*. Empty means "derive it", which is
        what an object without an override wants and what every pre-gh-915
        caller got.
    methods : list of dict or None
        The component's declared methods, needed to resolve ``exit``
        (gh-805 §H). Omitting it while ``exit`` is declared **raises** rather
        than falling back to the destroy body: a silent fallback would emit a
        binding that frees while both its doc faces say it finalizes, which is
        the exact silent-wrong outcome the key was filed to remove.

        **Deliberately required, with no default** (gh-856). It shipped
        optional, and four of this function's *eight* call sites were left
        unwired — including the two the docstring above and at `_init.py`
        describe as the ``jm apply`` replay path. The result inverted the
        feature: an object with no methods rendered fine, and an object
        declaring the finalizer ``exit`` exists to name was refused *because*
        it declared it. An argument that must be supplied for correctness must
        not be silently omittable: with no default, a forgotten call site is a
        ``TypeError`` the suite hits immediately, instead of a wrong render
        nobody sees until a downstream project runs ``jm apply``. (Runtime,
        not static — this repo has no mypy gate.) Pass ``C.methods(cfg, comp)``
        wherever a
        manifest is in hand — it is correct for creation *and* replay, since
        an absent component yields ``[]`` — and ``[]`` only where the render
        genuinely predates any method (the template seeds).
    properties : list of dict or None
        The component's properties: what an ``exit`` finalizer's
        ``status_errors`` message may name (gh-2470). ``__exit__`` raises
        the rows the finalizer's own binding raises, so it resolves the
        slots against the same scope. A path that omits this while a row
        names a property fails loudly in `format_raise_c`, naming it.

    Returns
    -------
    dict
        ``destroy_dealloc_call``, ``destroy_method_body``,
        ``destroy_exit_body``, ``destroy_pymethoddef`` (the ``_ext.c`` slots),
        ``destroy_c_ret`` / ``destroy_ret_stmt`` / ``destroy_ret_doc`` (the
        sacred ``_core.h``/``_core.c`` signature), and
        ``pyi_destroy_methods`` (the type stub).

    Examples
    --------
    >>> ctx = make_destroy_ctx("acq", "AcqObj", None, [], csym="acq",
    ...                        lends=False)
    >>> print(ctx["destroy_dealloc_call"], end="")
        if (self->handle)
            acq_destroy(self->handle);
    >>> ctx["destroy_c_ret"], ctx["destroy_ret_stmt"]
    ('void', '')
    >>> ctx = make_destroy_ctx("w", "WObj", {"name": "close",
    ...                                      "aliases": ["destroy"]}, [],
    ...                        csym="w", lends=False)
    >>> [ln for ln in ctx["destroy_pymethoddef"].splitlines()
    ...  if "PyCFunction" in ln]
    ['    {"close",  (PyCFunction)WObj_destroy,  METH_NOARGS,', \
'    {"destroy",  (PyCFunction)WObj_destroy,  METH_NOARGS,']

    Each entry carries the full glue docstring from :mod:`_gluedoc`, and names
    the teardown the way this object spells it:

    >>> "Equivalent to calling `close()`." in ctx["cm_exit_doc"]
    True
    """
    spec = dict(spec or {})
    # gh-1323: ONE resolution of "which C function destroys this", threaded
    # into every emitter below. Each used to build `<comp>_destroy` itself, so
    # `create_fn` could name a constructor whose counterpart jm never called.
    dfn = c_fn(csym, spec, create_fn)
    validate_destroy_spec(component, spec)
    fallible = spec.get("returns") == "int"
    # gh-2272: a method that releases the GIL can still be running when an
    # explicit teardown arrives on another thread. A lending object parks
    # its state for tp_dealloc (gh-2187), which a running call's reference
    # already holds off; every other object waits for the call here.
    # *releases* is passed only to render the OTHER status, which is how a
    # module fragment recognises a teardown jm wrote before the object
    # started or stopped releasing (`_object._relent_teardown`).
    if releases is None:
        releases = _inflight.releases(methods or [])
    waits = releases and not lends

    dealloc = handle_teardown(dfn, fallible=fallible)

    # gh-2187: an object that LENDS views (`_borrow.lends`) must not free
    # under them. Each view pins this object, not its memory, so an explicit
    # destroy()/__exit__ that freed left every outstanding view dangling.
    # Its teardown parks the state instead and tp_dealloc frees it, once the
    # last view and in-flight call have let go of self. A status has no
    # caller in tp_dealloc, so a fallible destroy cannot be deferred: that
    # pair is refused, pointing at the finalizer that can report one.
    if lends and fallible:
        raise Refusal(
            f"object '{component}': [{component}.destroy] returns = \"int\" "
            f"on an object that lends "
            f"{'its pointer as a capsule (gh-2346)' if lends == 'capsule' else 'views (gh-2187)'}"
            f". Its destroy() defers "
            f"the free to tp_dealloc, where a status has no caller to reach. "
            f"Report the failure from a finalizer instead: declare it as a "
            f"method and name it with `exit` (gh-805 §H)."
        )
    wake_name = str(spec.get("wake") or "")
    wake_call = ""
    if wake_name:
        if not lends:
            raise Refusal(
                f"object '{component}': [{component}.destroy] wake "
                f"'{wake_name}' on an object that lends no views. A wake "
                f"exists for a deferred free (gh-2187): it ends a blocking "
                f"call that still holds the object. This destroy() frees "
                f"at once, so nothing is left to wake."
            )
        if methods is None:
            raise Refusal(
                f"object '{component}': [{component}.destroy] wake "
                f"'{wake_name}' was declared, but this render path did not "
                f"supply the method list. Pass methods= to make_destroy_ctx."
            )
        wake_m = next((m for m in methods if m.get("name") == wake_name), None)
        if wake_m is None:
            declared = ", ".join(
                sorted(m.get("name", "") for m in methods if m.get("name"))
            )
            raise Refusal(
                f"object '{component}': [{component}.destroy] wake "
                f"'{wake_name}' is not a declared method. "
                f"Declared: {declared or 'none'}."
            )
        if (
            wake_m.get("arg_type", "void") != "void"
            or wake_m.get("return_type", "void") != "void"
            or wake_m.get("params")
        ):
            raise Refusal(
                f"object '{component}': [{component}.destroy] wake "
                f"'{wake_name}' must take the state alone and return "
                f'nothing (arg_type and return_type "void", no params): '
                f"destroy() calls it with the handle and no arguments."
            )
        wake_call = (
            f"        {C.method_c_symbol(csym, wake_m)}(self->handle);"
            "  /* gh-2187: wake */\n"
        )
    if lends:
        dealloc = (
            "    /* gh-2187: destroy() parks the state here instead of\n"
            f"       freeing it under {_lent_phrase(lends)[1]}\n"
            "       gone now, so the free is now. */\n"
            + handle_teardown(dfn, fallible=False)
            + f"    if (self->{PARK_FIELD})\n"
            f"        {dfn}(self->{PARK_FIELD});\n"
        )

    # gh-805 §H: `exit` redirects __exit__ at a finalizing method. Resolved
    # BEFORE the teardown body, because the destructor inherits the
    # finalizer's error/message when it states none of its own — the two are
    # one condition reached by two routes.
    exit_name = (spec or {}).get("exit") or ""
    exit_method: dict = {}
    if exit_name:
        if methods is None:
            raise ValueError(
                f"object '{component}': [{component}.destroy] exit "
                f"'{exit_name}' was declared, but this render path did not "
                f"supply the method list, so the finalizer cannot be "
                f"resolved. Pass methods= to make_destroy_ctx."
            )
        for m in methods:
            if m.get("name") == exit_name:
                exit_method = m
                break
        if not exit_method:
            declared = ", ".join(
                sorted(m.get("name", "") for m in methods if m.get("name"))
            )
            raise ValueError(
                f"object '{component}': [{component}.destroy] exit "
                f"'{exit_name}' is not a declared method. "
                f"Declared: {declared or 'none'}."
            )

    body = (
        _park_body(wake_call, _lent_phrase(lends)[0])
        if lends
        else _teardown_body(component, spec, exit_method or None, dfn, waits)
    )
    if releases:
        # The count lives on every releasing object, lending or not: the
        # region counts on it either way. A wait may have allocated its lock.
        dealloc += _inflight.free("self")

    names = destroy_py_names(spec)
    # gh-647: one definition of the teardown prose, rendered to both faces.
    # These two had drifted into disagreement -- the runtime table said
    # "Release resources." while the stub said "Release C resources
    # immediately." -- which is exactly what a shared definition prevents.
    # gh-915: the declared `class_name` when there is one. This said
    # `default_class_name` outright, so an object declaring
    # `class_name = "DDC"` had its teardown and context-manager prose talk
    # about a `Ddc` — a class the reader cannot find, in the docstring of the
    # class they are looking at. `ComponentW` stays the C symbol prefix; only
    # the prose moves.
    Component = class_name or C.default_class_name(component)
    _raises: list[tuple[str, str]] = []
    if fallible:
        # gh-864: the RESOLVED category, not the raw key. The emitter went
        # through `_inherited_error` and this did not, so with `exit` set the
        # stub's Raises said RuntimeError over a body raising ValueError —
        # a type checker blessing the wrong except clause.
        category = (
            _inherited_error(spec, exit_method)[0]
            if exit_method
            else (spec.get("error") or _DEFAULT_CATEGORY)
        )
        # gh-744: the description wraps like every other numpy description.
        # It landed at 173 columns as one line -- the section is indented 4
        # inside a docstring already indented 8, so the budget is narrower.
        # gh-869: and the wrapping is now the shared renderer's, not a second
        # hand-built copy of `Raises`/`------`/entry — `__exit__` needs the
        # same section from a different pair, and two builders of one section
        # is how the two faces get to disagree about it.
        _raises = [
            (
                category,
                "If the C destructor reports failure. Raised from an "
                "explicit call and from ``__exit__`` alike, so a failing "
                "teardown propagates out of a ``with`` block (gh-541)."
                + errno_note(_inherited_errno(spec, exit_method)),
            )
        ]

    def _doc_for(n: str) -> tuple[str, str]:
        """``(pyi_docstring, c_string_literal)`` for teardown name *n*."""
        gm = glue_methods(Component, close_name=n, lends=lends)[n]
        # gh-1951: a declared method naming the teardown describes it; its
        # `doc` is the docstring, on both faces.
        for row in methods or []:
            if row.get("name") == n and row.get("doc") and not row.get("fn"):
                gm = gm.with_header_block(verbatim_block(str(row["doc"])))
        return (
            "\n".join(gm.pyi_doc(raises=_raises)) + "\n",
            _build_ml_doc(gm.c_doc_lines(raises=_raises)),
        )

    pmd = ""
    pyi = ""
    for n in names:
        _pyi_doc, _c_doc = _doc_for(n)
        pmd += (
            f'    {{"{n}",  (PyCFunction){ComponentW}_destroy,  METH_NOARGS,\n'
            f"     {_c_doc}}},\n"
        )
        pyi += f"\n    def {n}(self) -> None:\n{_pyi_doc}"

    # gh-647: the context-manager pair. Built here because this is where the
    # teardown's Python name is settled -- __exit__'s prose names it, and a
    # reader-shaped object calls it `close`, not `destroy`.
    #
    # gh-805 §H: when `exit` redirects __exit__ at a finalizer, the prose has
    # to follow the CALL, not the teardown. Both faces read `_cm`, so passing
    # the finalizer's name here is what keeps the runtime __doc__ and the
    # `.pyi` from saying "destroy" over a body that closes -- the failure the
    # issue calls out as undetectable, since a doc-parity gate compares the
    # two faces against each other and both would carry the same wrong word.
    _cm = glue_methods(
        Component,
        close_name=exit_name or names[0],
        finalizes=bool(exit_name),
        exit_can_fail=_exit_raise(component, spec, exit_method) is not None,
    )

    # The `__exit__` signature is built from the same param list that drives
    # its documented Parameters section, so the two cannot disagree. Defaults
    # keep it as permissive as the METH_VARARGS binding actually is.
    _exit_sig = _cm["__exit__"].pyi_params(defaults=True)

    # gh-869: __exit__'s OWN Raises. It is not `_raises`: with `exit` set the
    # body calls the finalizer rather than the destructor, so the pair and the
    # sentence both move with the call. Without `exit` the two coincide, and
    # they coincide because both come from `_exit_raise` — not because two
    # builders happened to agree.
    _exit_pair = _exit_raise(component, spec, exit_method)
    _exit_raises: list[tuple[str, str]] = []
    if _exit_pair is not None:
        from ._diagnostics import status_rows_raises_doc

        # gh-2470: the finalizer's rows raise first, as `_exit_body` emits.
        _exit_raises = status_rows_raises_doc(
            list(exit_method.get("status_errors") or []), exit_name
        ) + [
            (
                _exit_pair[0],
                (
                    f"If ``{exit_name}()`` reports failure. ``__exit__`` "
                    f"calls it and raises what it raises, so a failed "
                    f"finalize propagates out of the ``with`` block "
                    f"(gh-805 §H)." + errno_note(exit_method)
                )
                if exit_method
                else _raises[0][1],
            )
        ]

    return {
        "cm_enter_doc": _build_ml_doc(_cm["__enter__"].c_doc_lines()),
        "cm_exit_doc": _build_ml_doc(
            _cm["__exit__"].c_doc_lines(raises=_exit_raises)
        ),
        "pyi_enter_doc": "\n".join(_cm["__enter__"].pyi_doc()),
        "pyi_exit_doc": "\n".join(
            _cm["__exit__"].pyi_doc(raises=_exit_raises)
        ),
        "pyi_exit_sig": _exit_sig,
        "destroy_dealloc_call": dealloc,
        # gh-2187: where a lending object's teardown parks its state.
        "destroy_fields": (
            (
                f"    {csym}_state_t *{PARK_FIELD};"
                "  /* gh-2187: freed by tp_dealloc */\n"
                if lends
                else ""
            )
            + (_inflight.struct_field() if releases else "")
        ),
        "destroy_method_body": body,
        # gh-805 §H: the two were one string on purpose (gh-541 — the explicit
        # call and the context manager must agree about raising). They still
        # are whenever `exit` is absent; when it is present they are two
        # DIFFERENT C calls, and the agreement that matters moves with it —
        # __exit__ now shares its raise semantics with the finalizer it calls.
        "destroy_exit_body": (
            _exit_body(
                component,
                exit_method,
                _exit_pair,
                csym=csym,
                properties=properties,
            )
            if exit_method
            else _keep_first(body, "if (rc != 0)")
            if fallible
            else body
        ),
        "destroy_pymethoddef": pmd,
        "destroy_c_ret": "int" if fallible else "void",
        "destroy_ret_stmt": "\n    return 0;" if fallible else "",
        "destroy_ret_doc": (
            "\n * @return 0 on success, non-zero on failure."
            if fallible
            else ""
        ),
        "pyi_destroy_methods": pyi,
    }
