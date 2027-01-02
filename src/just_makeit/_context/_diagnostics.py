"""_diagnostics — context builders for declarative Python-level diagnostics.

`make_warnings_ctx` (gh-481) emits a ``PyErr_WarnEx`` guarded by a bool field
on the state struct, right after a *successful* construction.

Why it has to be generated rather than hand-written: C has no channel for
"succeeded, but with a caveat". ``create()`` returns non-NULL or it doesn't, so
a Python warning is literally unrepresentable in C and could only ever be
hand-patched into the ``_ext.c`` glue. That glue is regenerated wholesale from
the manifest, and jm's own sanctioned way to pick up a new declarative field on
an existing object is to delete the fragment and let ``jm apply`` recreate it —
which silently dropped the patch, with no diagnostic. Declaring the warning
here makes it survive that round-trip like any other generated boilerplate.

`make_errors_ctx` (gh-482) is its sibling: translating a ``create()`` failure
into the exception the component actually meant, instead of the blanket
``MemoryError`` the glue used to hardcode. Not an expressiveness gap — C can
already signal failure by returning NULL. The gap was that jm mistranslated the
failure on arrival, reporting a bad-parameter refusal as an allocation error.
So the fix lives in the translation, not in a new post-construction hook.

The two are siblings, not twins, and the asymmetry is deliberate:

- A warning is a **table array** (`[[<comp>.warnings]]`): a component can have
  any number of best-effort caveats, each keyed on a different state field.
- An error is a **scalar pair** (`create_error` / `create_error_message`):
  ``create()`` has exactly one failure channel — a NULL return — so there is
  exactly one translation to declare.

That single channel is also this feature's known limit. NULL is NULL: with
`create_error` declared, *every* create() failure reports as that category,
including a genuine allocation failure. Distinguishing reasons would need an
err out-param, which changes ``create()``'s signature in the sacred
``_core.h``/``_core.c`` and requires the component to set the code itself. That
was scoped out deliberately — see the `gh-482-errors-wip` branch. Both builders
here stay pure glue: no sacred file is touched by either.
"""

from __future__ import annotations

import re
import textwrap
from collections.abc import Iterable

from .. import _csym as CSYM
from .._keys import truthy
from .._keys import is_set

# Message prose is authored by a human and lands inside a C string literal.
_C_ESCAPES = str.maketrans(
    {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\r": "\\r"}
)

# A bare identifier names a bool-ish field on the state struct and is reached
# through the handle for the author. Anything else is taken as a complete C
# expression (gh-601) — see `condition_expr`.
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def condition_expr(condition: str) -> str:
    """The C a warning's ``if`` tests, from its declared *condition*.

    gh-601. A property's ``expr`` takes arbitrary C and a warning's condition
    had to be a bare identifier, and the strict one is the one that needed to
    be flexible: the shape that must reach through a pointer is the
    **forwarder** — an object whose state struct is a handle onto a shared
    engine::

        typedef struct {
            acq_state_t *engine;
        } burst_acq_state_t;

    There is no bool field on that struct and there never will be, since
    adding one would duplicate state that already exists on the engine and
    have to be kept in sync. So every property on such an object goes through
    ``expr``, and its one warning was the only thing in the file that could
    not be declared at all — leaving a hand-written block in an otherwise
    fully generated fragment, to be re-applied by hand after every
    regeneration. The reporter lost it once already, and a regeneration is
    exactly when nobody is looking for a missing runtime warning.

    A bare identifier keeps its existing meaning, so every manifest written
    before this renders byte-for-byte as it did:

    >>> condition_expr("underpowered")
    'self->handle->underpowered'

    Anything else is used verbatim, exactly as ``expr`` is — the author
    supplies the whole reach, and jm does not guess where it starts:

    >>> condition_expr("self->handle->engine->underpowered")
    'self->handle->engine->underpowered'
    """
    return (
        f"self->handle->{condition}" if _IDENT.match(condition) else condition
    )


# Project-wide line budget (CLAUDE.md: 79 cols for all languages).
_MAX_COL = 79


def _c_string_literal(message: str, indent: int) -> str:
    """Render `message` as one or more adjacent C string literals.

    C concatenates adjacent string literals, so a long message wraps across
    lines without changing its value. Each continuation line is aligned to
    `indent` so the result survives clang-format unchanged.

    Parameters
    ----------
    message : str
        Raw prose. Escaped for C; not otherwise transformed.
    indent : int
        Column at which each literal starts.

    Returns
    -------
    str
        Newline-joined literals, no trailing newline. Always at least one
        literal, so an empty message renders as ``""``.

    Examples
    --------
    >>> _c_string_literal("hi", 4)
    '    "hi"'
    >>> print(_c_string_literal("a" * 80, 4)[:20])
        "aaaaaaaaaaaaaaa
    """
    escaped = message.translate(_C_ESCAPES)
    # Budget: the indent, the two quotes, and (worst case) a trailing comma.
    budget = _MAX_COL - indent - 3
    if budget < 8:  # pathological indent — don't try to be clever
        return f'{" " * indent}"{escaped}"'

    words = escaped.split(" ")
    lines: list[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}" if cur else w
        if cur and len(cand) > budget:
            lines.append(cur)
            cur = w
        else:
            cur = cand
    if cur or not lines:
        lines.append(cur)

    pad = " " * indent
    # Re-add the separating space to every line but the last, so the
    # concatenated literal reads identically to the input.
    out = [
        f'{pad}"{ln}{" " if i < len(lines) - 1 else ""}"'
        for i, ln in enumerate(lines)
    ]
    return "\n".join(out)


def _rc_raise_c(
    category: str,
    message: str,
    indent: int = 21,
    *,
    pad: int = 8,
    fail: str = "return NULL;",
    why: str = "",
    status: str = "",
) -> str:
    """The ``PyErr_Format`` that turns a failing return code into an exception.

    Shared by ``status_return``, ``error_negative`` (gh-823 Ask D) and the
    ``exit`` finalizer (gh-805 §H), and by a ``variable_output`` method's
    signed count (gh-2012), whose negative value is the same code read the
    same way. It lives here, beside `_c_string_literal`,
    rather than in `_methods` — the third caller is in `_destroy`, and a
    teardown emitter reaching into the method renderer for its raise is how
    the two spellings this docstring describes came apart in the first place.
    The callers
    disagree about *which* codes are failures — ``!= 0`` against ``< 0`` — and
    about what happens afterwards, so the test and the success path stay with
    each caller. Everything from the raise inwards is one concept, and it had
    two implementations: ``error_negative`` routed the author's text through
    `_c_string_literal` as an **argument**, while ``status_return`` spliced the
    method name straight into the format string and hard-coded
    ``PyExc_ValueError``.

    That split is the reason ``status_return`` could not carry a message: the
    keys existed, and only one of the two emitters read them.

    Parameters
    ----------
    category : str
        An `_config.ERROR_CATEGORIES` name, already validated at declaration
        time — ``"ValueError"`` when the author declared nothing.
    message : str
        The author's prose, or the derived ``"<name> failed"``. Passed as an
        **argument** to a fixed ``"%s (rc=%lld)"`` format, never as the format
        itself: spliced in as the format, a ``%`` in ordinary prose ("100%
        done") becomes a live conversion with no argument behind it, and
        ``PyErr_Format`` walks off the end of its varargs — on the error path
        only, which is the path least likely to be exercised before a release.
    indent : int
        Continuation-line indent for the rendered literal, and for the
        ``(long long)_rc`` argument after it.
    pad : int, keyword-only
        Column of the statements. 8 is a raise in a function body's ``if``;
        a raise nested one block deeper (a ``variable_output`` method's
        ``out=`` branch, gh-2012) passes 12, with *indent* moved by the same
        4, so the literal is wrapped for the column it is printed at rather
        than shifted past 79 after wrapping.
    fail : str, keyword-only
        The statement that leaves the function once the exception is set.
        ``return NULL;`` in a wrapper returning a ``PyObject *``; a
        property's setter is a ``setter`` slot returning ``int``, so it
        passes ``return -1;`` (gh-2182) -- the same knob, for the same
        reason, as `_parse.capsule_unwrap_c`'s.

    Notes
    -----
    ``%lld`` + ``(long long)`` rather than ``%d``: ``error_negative``'s return
    may be ``int64_t``, and truncating it mangles precisely the error code
    worth reading. ``status_return``'s ``_rc`` is an ``int``, which widens
    losslessly — so unifying on the wider conversion removes a difference
    rather than parameterising one, and the rendered message is unchanged
    (``"<name> failed (rc=-4)"`` either way).

    Examples
    --------
    >>> print(_rc_raise_c("OSError", "seek failed", indent=25, pad=12), end="")
                PyErr_Format(PyExc_OSError, "%s (rc=%lld)",
                             "seek failed",
                             (long long)_rc);
                return NULL;

    *why* is a method's ``why = true`` (gh-2574, gh-2407): the C expression
    holding the sentence the kernel wrote, or empty. With one, the raise is
    `reason_raise_c`'s -- the sentence as *category* when there is one, this
    message and code when there is not -- and the code is NOT appended to
    the sentence, which names the refusal better than a number does.

    >>> print(_rc_raise_c("OSError", "seek failed", why="_why"), end="")
            if (_why)
                PyErr_SetString(PyExc_OSError, _why);
            else
                PyErr_Format(PyExc_OSError, "%s (rc=%lld)",
                             "seek failed",
                             (long long)_rc);
            return NULL;

    *status* is a ``status_out`` method's row switch (gh-2584): the
    ``switch (_status)`` `_borrow.status_out_switch_c` renders at column 8,
    placed ahead of the raise at *pad*. A matching row raises and returns;
    falling out of it is this raise, the declared one.
    """
    # Under `why` the raise sits one block deeper (`reason_raise_c`'s
    # `else`), so the literal is wrapped for its real column and handed over
    # relative to the raise's own, as that emitter takes it.
    deeper = 4 if why else 0
    cut = pad + deeper
    literal = "\n".join(
        ln[cut:]
        for ln in _c_string_literal(message, indent + deeper).split("\n")
    )
    statement = (
        f'PyErr_Format(PyExc_{category}, "%s (rc=%lld)",\n'
        f"{literal},\n"
        f"{' ' * (indent - pad)}(long long)_rc);\n"
    )
    return (
        _at(status, pad)
        + reason_raise_c(statement, why, pad, category)
        + f"{' ' * pad}{fail}\n"
    )


def _at(block: str, pad: int) -> str:
    """*block*, rendered at column 8, moved to column *pad* (gh-2584).

    >>> _at("        x;\\n", 12)
    '            x;\\n'
    >>> _at("", 12)
    ''
    """
    return textwrap.indent(block, " " * (pad - 8)) if pad > 8 else block


def empty_raise_c(
    category: str,
    message: str,
    decrefs: str = "",
    indent: int = 24,
    ret: bool = True,
    *,
    pad: int = 8,
    why: str = "",
    status: str = "",
) -> str:
    """The raise for a ``variable_output`` kernel that wrote nothing (gh-1159).

    Sibling of `_rc_raise_c`, and here for the reason that one's docstring
    gives: everything from the raise inwards is one concept, and it has been
    two implementations before. What differs is only what there is to say.
    `_rc_raise_c` appends ``(rc=%lld)`` because a status code is the whole
    finding; here the count is ``0`` by construction, so printing it adds a
    number the reader already knows and `PyErr_SetString` is the honest form.

    *decrefs* is spliced ahead of the raise. A refusal happens after the
    output array exists, and the two call paths hold different objects -- the
    ``out=`` path an ``out_arr`` it borrowed, the allocate path the arrays it
    just made -- so the caller supplies its own cleanup rather than this
    guessing. That difference is exactly what made the hand-written version of
    this a per-path copy: doppler wrote it six times, and the two paths even
    name the array differently, so copying one into the other is a compile
    error if you are lucky and a leak if you are not.

    *ret* False leaves off the ``return NULL;``, for a caller that puts the
    raise under a condition and returns once after it -- `reason_raise_c`'s
    ``else`` branch takes a single statement (gh-1614).

    It is also the raise for a declared ``error_sentinel`` (gh-2012), for
    the reason it is this one's: the value tested is the sentinel by
    construction, so there is no code worth appending -- and ``(long long)``
    of ``SIZE_MAX`` would print ``-1``, a number the kernel never returned.

    *pad* is the statements' column, as `_rc_raise_c`'s: 12 for a raise one
    block deeper, with *indent* moved by the same 4.

    Examples
    --------
    >>> print(empty_raise_c("ValueError", "bad length", indent=0))
            PyErr_SetString(PyExc_ValueError,
    "bad length");
            return NULL;
    <BLANKLINE>

    *why* is `_rc_raise_c`'s: a method's ``why = true`` sentence, raised
    through `reason_raise_c` in place of *message* when the kernel wrote
    one (gh-2574). *decrefs* then runs first, on a line of its own.

    >>> print(empty_raise_c("ValueError", "empty", "Py_DECREF(a); ",
    ...                     why="_why"), end="")
            Py_DECREF(a);
            if (_why)
                PyErr_SetString(PyExc_ValueError, _why);
            else
                PyErr_SetString(PyExc_ValueError,
                                "empty");
            return NULL;

    *status* is `_rc_raise_c`'s: a ``status_out`` method's row switch
    (gh-2584), after *decrefs* and ahead of the raise.
    """
    lead = " " * pad
    if status:
        # gh-2584: the rows run after the release, like the raise below,
        # since a matching row returns from the wrapper.
        if decrefs.strip():
            status = f"{lead}{decrefs.strip()}\n" + _at(status, pad)
            decrefs = ""
        else:
            status = _at(status, pad)
    if not why:
        return (
            status + f"{lead}{decrefs}"
            f"PyErr_SetString(PyExc_{category},\n"
            f"{_c_string_literal(message, indent)});\n"
            + (f"{lead}return NULL;\n" if ret else "")
        )
    literal = "\n".join(
        ln[pad + 4 :]
        for ln in _c_string_literal(message, indent + 4).split("\n")
    )
    return (
        status
        + (f"{lead}{decrefs.strip()}\n" if decrefs.strip() else "")
        + reason_raise_c(
            f"PyErr_SetString(PyExc_{category},\n{literal});\n",
            why,
            pad,
            category,
        )
        + (f"{lead}return NULL;\n" if ret else "")
    )


#: The local a refusal's reason lands in, when jm passes its address to a C
#: function declared with a trailing ``const char **why`` (gh-1706).
WHY_LOCAL = "_why"

#: The declaration of `WHY_LOCAL`, ahead of the call that fills it. NULL is
#: the C side's "no reason": a function that refuses without saying why, or
#: one that succeeds, leaves it untouched.
WHY_DECL = f"const char *{WHY_LOCAL} = NULL;"

#: The trailing C parameter a ``why`` switch appends (gh-1706): a module
#: function's ``why``, an object's or a view's ``create_why`` (gh-2552).
#: LAST, after `out` and every other parameter jm appends, because that is
#: where a C API puts the optional out-param that names a refusal
#: (``f(spec, out, max, &why)``), and one fixed place is what lets the
#: prototype, the stub and the binding's call agree without a position key.
WHY_C_PARAM = "const char **why"

#: The argument the binding passes for `WHY_C_PARAM`: the address of the
#: `WHY_LOCAL` that `WHY_DECL` declares.
WHY_C_ARG = f"&{WHY_LOCAL}"


def append_why(text: str, fn: str, arg: str = WHY_C_PARAM) -> str:
    """*text* with *arg* appended to the parameter list of *fn*'s first
    appearance (gh-2574, gh-2407).

    THE one place a method's ``why`` lands in C: the ``_core.h`` prototype
    and the ``_core.c`` stub get `WHY_C_PARAM`, the binding's kernel call
    `WHY_C_ARG`. LAST, after every parameter jm or the author put there --
    `WHY_C_PARAM`'s rule -- so the three cannot disagree about where it is
    whatever shape built the list in front of it: a method has a dozen
    prototype shapes and two builders of each, and threading the parameter
    through all of them is the copy that drifts.

    *fn* is matched as a whole identifier followed by ``(``, so a
    variable-output kernel's ``<fn>_max_out`` sibling, declared beside it,
    is not the one changed. Raises ``RuntimeError`` (a jm bug, not a
    refusal) when *fn* is not there: a render that silently dropped the
    parameter is the defect this exists to make impossible.

    Examples
    --------
    >>> append_why("size_t f_max_out(s_t *state);\\nint f(s_t *state, "
    ...            "float *out);", "f").split("\\n")[1]
    'int f(s_t *state, float *out, const char **why);'
    >>> append_why("k(self->handle, (size_t)n)", "k", WHY_C_ARG)
    'k(self->handle, (size_t)n, &_why)'
    """
    m = re.search(rf"\b{re.escape(fn)}\s*\(", text)
    if m is None:
        raise RuntimeError(f"append_why: no call or declaration of {fn}")
    depth = 0
    for i in range(m.end() - 1, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return f"{text[:i]}, {arg}{text[i:]}"
    raise RuntimeError(f"append_why: unbalanced parameter list of {fn}")


#: The local a count method's refusal CAUSE lands in, under ``status_out =
#: true`` (gh-2584): the kernel writes the code naming why it refused, and
#: the method's ``status_errors`` rows map it to an exception class.
STATUS_LOCAL = "_status"

#: The declaration of `STATUS_LOCAL`. Zero before the call, so a kernel that
#: refuses without writing a cause matches no row (unless the author maps 0)
#: and the method's own declared raise answers.
STATUS_DECL = f"int {STATUS_LOCAL} = 0;"

#: The C parameter ``status_out`` adds: BEFORE `WHY_C_PARAM` when both are
#: declared, so the two trailing out-params sit in one fixed order the
#: prototype, the stub and the call all take from `append_tail`.
STATUS_C_PARAM = "int *status"

#: The argument the binding passes for `STATUS_C_PARAM`.
STATUS_C_ARG = f"&{STATUS_LOCAL}"


def append_tail(
    text: str, fn: str, *, status: bool, why: bool, call: bool = False
) -> str:
    """*text* with a method's trailing out-params appended to *fn*'s
    parameter list: ``int *status`` (gh-2584), then ``const char **why``
    (gh-2574).

    `append_why` applied once per parameter, in that order, so the one
    insertion rule places both and they cannot land in different orders on
    the prototype, the stub and the binding's call. *call* picks the
    argument spelling (`STATUS_C_ARG`, `WHY_C_ARG`) over the declaration's.
    Every writer of a method kernel's parameter list comes through here.

    Examples
    --------
    >>> append_tail("int f(s_t *state);", "f", status=True, why=True)
    'int f(s_t *state, int *status, const char **why);'
    >>> append_tail("f(self->handle)", "f", status=True, why=False,
    ...             call=True)
    'f(self->handle, &_status)'
    >>> append_tail("f(x)", "f", status=False, why=False)
    'f(x)'
    """
    for on, param, arg in (
        (status, STATUS_C_PARAM, STATUS_C_ARG),
        (why, WHY_C_PARAM, WHY_C_ARG),
    ):
        if on:
            text = append_why(text, fn, arg if call else param)
    return text


def method_status(m: dict) -> str:
    """The C local a count method's refusal cause is in, or ``""``
    (gh-2584).

    `STATUS_LOCAL` when the method declares ``status_out = true``: its
    kernel takes `STATUS_C_PARAM` and the binding passes `STATUS_C_ARG`,
    reading it only when the method's declared refusal fires. Only
    ``True`` counts; any other value is refused at load
    (`method_status_out_errors`).

    Examples
    --------
    >>> method_status({"name": "m", "status_out": True})
    '_status'
    >>> method_status({"name": "m", "status_out": "yes"})
    ''
    """
    return STATUS_LOCAL if truthy(m.get("status_out")) else ""


#: The local a call's ``errno`` is saved in, before anything else can
#: change it (gh-3208).
ERRNO_LOCAL = "_jm_errno"

#: The binding-side field an object keeps its path in, for ``e.filename``:
#: the constructor's ``path`` param as `str`, or NULL (gh-3208).
FILENAME_FIELD = "_jm_filename"


def saves_errno(table: dict) -> bool:
    """Whether *table* -- a method, a ``destroy`` table -- declares
    ``error_errno`` (gh-3208).

    >>> saves_errno({"error_errno": True}), saves_errno({})
    (True, False)
    """
    return truthy(table.get("error_errno"))


def errno_call_c(stmt: str, pad: str = "    ") -> str:
    """*stmt*, a kernel call, with ``errno`` cleared before and saved after.

    Cleared, so an old value is never reported as this call's; saved at
    once, and inside a released region, since taking the GIL back may change
    it (gh-3208). `ERRNO_LOCAL` is declared by the caller.

    >>> print(errno_call_c("    y = f(h);\\n"), end="")
        errno = 0;
        y = f(h);
        _jm_errno = errno;
    """
    return f"{pad}errno = 0;\n{stmt}{pad}{ERRNO_LOCAL} = errno;\n"


def errno_raise_c(
    table: dict,
    why: str = "",
    *,
    text: str = "",
    pad: int = 8,
    fail: str = "return NULL;",
    message: str = "",
    filename: bool = False,
) -> str:
    """The raise of a refusal whose ``errno`` was saved (gh-3208).

    Goes ahead of the site's own raise and after its ``status_errors``
    rows: with ``errno`` left at 0 it does nothing, and the error is the one
    the site raised before the key existed.

    The text is the C library's sentence when it gave one (*why*), else what
    the site says of itself, and the system's reason follows it. What the
    site says is *text*, a C expression making a new ``str``, or the declared
    *message*; with neither the reason stands alone, since jm's own
    ``"flush failed (rc=-1)"`` says less than it does.

    Empty unless *table* declares ``error_errno``, so its binding is
    unchanged.

    Examples
    --------
    >>> t = {"error_errno": True, "error_message": "cannot flush"}
    >>> print(errno_raise_c(t, message=t["error_message"]), end="")
            if (_jm_errno) {
                jm_oserror(_jm_errno,
                           PyUnicode_FromString(
                               "cannot flush"),
                           NULL);
                return NULL;
            }
    >>> print(errno_raise_c(t, "_why", filename=True), end="")
            if (_jm_errno) {
                jm_oserror(_jm_errno,
                           _why ? PyUnicode_FromFormat("%s", _why) : NULL,
                           self->_jm_filename);
                return NULL;
            }
    >>> errno_raise_c({})
    ''
    """
    if not saves_errno(table):
        return ""
    lead = " " * pad
    arg = lead + " " * 15
    if not text and message:
        text = (
            "PyUnicode_FromString(\n"
            + _c_string_literal(message, pad + 19)
            + ")"
        )
    if why:
        text = f'{why} ? PyUnicode_FromFormat("%s", {why}) : {text or "NULL"}'
    return (
        f"{lead}if ({ERRNO_LOCAL}) {{\n"
        f"{lead}    jm_oserror({ERRNO_LOCAL},\n"
        f"{arg}{text or 'NULL'},\n"
        f"{arg}{'self->' + FILENAME_FIELD if filename else 'NULL'});\n"
        f"{lead}    {fail}\n"
        f"{lead}}}\n"
    )


def why_fn(m: dict) -> str:
    """The C function asked for a method's reason after it failed, or ``""``.

    gh-3208. ``why = true`` adds a parameter to the kernel; ``why_fn`` is for
    a public kernel whose signature is settled: ``const char *fn(const
    state *)``, NULL for no reason.

    >>> why_fn({"why_fn": " w_error "}), why_fn({})
    ('w_error', '')
    """
    return str(m.get("why_fn") or "").strip()


def why_fn_c(m: dict, handle: str, pad: int = 8) -> str:
    """The declaration of `WHY_LOCAL`, filled by `why_fn`, or ``""``.

    The first statement of the failure branch, so a call that succeeded never
    asks, and the reason is read while the GIL is held.

    >>> print(why_fn_c({"why_fn": "w_error"}, "_jm_h"), end="")
            const char *_why = w_error(_jm_h);
    """
    fn = why_fn(m)
    return (
        f"{' ' * pad}const char *{WHY_LOCAL} = {fn}({handle});\n" if fn else ""
    )


def errno_note(table: dict) -> str:
    """What a ``Raises`` entry adds under ``error_errno``, or ``""``.

    >>> errno_note({"error_errno": True})[:38]
    ' When the C call set ``errno``, the ex'
    """
    if not saves_errno(table):
        return ""
    return (
        " When the C call set ``errno``, the exception carries it"
        + (" and the file's name" if table.get("error_filename") else "")
        + ", its text ends with the system's reason, and its class is the "
        "``OSError`` subclass for that number (gh-3208)."
    )


def kept_filename(tables: "Iterable[dict]") -> str:
    """The constructor's path param the object keeps for ``e.filename``.

    *tables* is every table of one class that may declare ``error_filename``:
    its methods, its ``destroy`` and its constructor's own (gh-3208). One
    object keeps one path, which `_config.filename_errors` holds them to.

    >>> kept_filename([{}, {"error_errno": True, "error_filename": "path"}])
    'path'
    >>> kept_filename([{"error_errno": True}])
    ''
    """
    return next(
        (str(t["error_filename"]) for t in tables if t.get("error_filename")),
        "",
    )


#: The refusals of a returned scalar, where ``error_errno`` and ``why_fn``
#: are read (gh-3208).
SCALAR_REFUSALS = (
    "status_return",
    "error_negative",
    "error_sentinel",
    "short_count",
)


def method_errno_errors(
    where: str, m: dict, params: "list[str]", *, handle: bool = False
) -> "list[str]":
    """Why method *m*'s ``error_errno``, ``error_filename`` or ``why_fn``
    cannot be generated, or ``[]`` (gh-3208).

    ``errno`` is an ``OSError``'s, so ``error`` names it, and a filename is
    the third argument of an ``OSError`` that has a number. All three are
    read where a returned scalar is refused (`SCALAR_REFUSALS`) and nowhere
    else. Whether ``error_filename`` names a path of the constructor is asked
    by `filename_errors`, which knows the constructor. Shares
    `method_why_errors`' signature.

    Examples
    --------
    >>> ok = {"status_return": True, "error": "OSError", "error_errno": True}
    >>> method_errno_errors("m", ok, [])
    []
    >>> method_errno_errors("m", {**ok, "error": "ValueError"}, [])
    ['m: error_errno needs error = "OSError": no other exception carries \
errno.']
    >>> method_errno_errors("m", {**ok, "why_fn": "f", "why": True}, [])
    ['m: why and why_fn are two sources for one sentence. Drop one.']
    >>> method_errno_errors("m", {"error_filename": "path"}, [])
    ['m: error_filename needs error_errno = true: an OSError takes a \
filename only beside a number.']
    """
    fn = why_fn(m)
    if m.get("error_filename") and not saves_errno(m):
        return [
            f"{where}: error_filename needs error_errno = true: an OSError "
            "takes a filename only beside a number."
        ]
    if not saves_errno(m) and not fn:
        return []
    keys = [k for k in ("error_errno", "why_fn") if is_set(m, k)]
    other = next(
        (
            k
            for k in (
                "varargs",
                "manual_stub",
                "codec",
                "batch",
                "variable_output",
                "borrow",
                "single",
                "result_fields",
            )
            if is_set(m, k)
        ),
        "",
    )
    if other or not any(is_set(m, k) for k in SCALAR_REFUSALS):
        return [
            f"{where}: {' and '.join(keys)} "
            f"{'is' if len(keys) == 1 else 'are'} read where a returned "
            f"scalar is refused ({', '.join(SCALAR_REFUSALS)}), and "
            + (
                f"{other} renders another result"
                if other
                else "none is declared"
            )
            + ". Declare one, or drop "
            + ("it." if len(keys) == 1 else "them.")
        ]
    if fn and truthy(m.get("why")):
        return [
            f"{where}: why and why_fn are two sources for one sentence. "
            "Drop one."
        ]
    if fn and not re.fullmatch(r"[A-Za-z_]\w*", fn):
        return [f"{where}: why_fn '{fn}' is not a C function name."]
    if saves_errno(m) and m.get("error") != "OSError":
        return [
            f'{where}: error_errno needs error = "OSError": no other '
            "exception carries errno."
        ]
    return []


#: The refusals ``status_out`` reads the cause of (gh-2584): a returned
#: COUNT's. A ``status_return`` method's status is its return value.
COUNT_REFUSALS = (
    "error_negative",
    "error_on_empty",
    "error_sentinel",
    "short_count",
)


def short_count_input(m: dict) -> str:
    """The array input whose length *m*'s ``short_count`` is held to, or
    ``""`` when there is not exactly one (gh-3207).

    ``x`` for a ``T[]`` ``arg_type``, the name the binding parses it under;
    else the one ``T[]`` param the call only reads. An ``out = true`` array
    is written, so its length says nothing about what the kernel took. The
    binding's local is ``<name>_len``.

    Examples
    --------
    >>> short_count_input({"arg_type": "float[]"})
    'x'
    >>> short_count_input({"params": [{"name": "s", "type": "uint8_t[]"}]})
    's'
    >>> short_count_input({"arg_type": "float[]",
    ...                    "params": [{"name": "s", "type": "uint8_t[]"}]})
    ''
    """
    from .._types import param_writable

    names = ["x"] if str(m.get("arg_type") or "").endswith("[]") else []
    names += [
        str(p.get("name", ""))
        for p in m.get("params") or []
        if isinstance(p, dict)
        and str(p.get("type", "")).endswith("[]")
        and not param_writable(p)
    ]
    return names[0] if len(names) == 1 else ""


def method_short_count_errors(
    where: str, m: dict, params: "list[str]", *, handle: bool = False
) -> "list[str]":
    """Why method *m*'s ``short_count`` cannot be generated, or ``[]``
    (gh-3207).

    The kernel returns how many elements of its array input it took, so the
    test needs that count and that length: a ``size_t`` return the binding
    hands back (`result_shape` ``fixed``, with nothing replacing the return)
    and exactly one array the call reads. A second refusal value for one
    count is refused, as ``error_sentinel`` beside ``error_negative`` is.
    Asked by the manifest's load and by ``jm method``, as
    `method_why_errors` is, whose signature it shares.

    Examples
    --------
    >>> ok = {"short_count": True, "arg_type": "float[]",
    ...       "return_type": "size_t"}
    >>> method_short_count_errors("m", ok, [])
    []
    >>> method_short_count_errors("m", {**ok, "return_type": "int"}, [])
    ["m: short_count compares a size_t count with the length of the array \
input, but the method returns 'int'. Return size_t, or drop it."]
    >>> method_short_count_errors("m", {**ok, "arg_type": "void"}, [])
    ['m: short_count needs exactly one array input to compare the count \
with. Declare one (arg_type = "float[]"), or drop it.']
    >>> method_short_count_errors("m", {**ok, "status_return": True}, [])
    ['m: short_count reads the returned count, but status_return gives the \
return another meaning or renders a binding that never returns it. Drop one \
of the two.']
    """
    # A batch row is `_method.batch_why_not`'s, which refuses every key its
    # binding does not read.
    if not truthy(m.get("short_count")) or truthy(m.get("batch")):
        return []
    other = next(
        (
            k
            for k in (
                "varargs",
                "manual_stub",
                "codec",
                "variable_output",
                "borrow",
                "single",
                "result_fields",
                "status_return",
                "error_negative",
                "error_sentinel",
                "error_on_empty",
                "multi_output",
                "out_type",
            )
            if is_set(m, k)
        ),
        "",
    )
    if other:
        return [
            f"{where}: short_count reads the returned count, but {other} "
            "gives the return another meaning or renders a binding that "
            "never returns it. Drop one of the two."
        ]
    ret = m.get("return_type", "float _Complex")
    if ret != DEFAULT_COUNT_TYPE:
        return [
            f"{where}: short_count compares a {DEFAULT_COUNT_TYPE} count with "
            f"the length of the array input, but the method returns {ret!r}. "
            f"Return {DEFAULT_COUNT_TYPE}, or drop it."
        ]
    if not short_count_input(m):
        return [
            f"{where}: short_count needs exactly one array input to compare "
            'the count with. Declare one (arg_type = "float[]"), or drop it.'
        ]
    return []


def method_status_out_errors(
    where: str, m: dict, params: "list[str]", *, handle: bool = False
) -> "list[str]":
    """Why method *m*'s ``status_out`` cannot be generated, or ``[]``
    (gh-2584).

    `method_why_errors`' refusals, for the parameter ``status_out`` adds:
    a value that is not a bool, no count refusal for the cause to be read
    on (one of `COUNT_REFUSALS`), ``status_return`` -- whose status IS the
    return value, which its ``status_errors`` rows already match -- and a
    parameter named ``status``, which would collide with the one jm
    appends. A ``kind = "handle"`` method's only refusal is a non-zero
    ``int`` return, which is that same status, so it is refused there for
    the ``status_return`` reason. A ``status_out`` with no
    ``status_errors`` rows would change only the C signature, so it is
    refused too. Asked by the manifest's load and by
    ``jm method``, as `method_why_errors` is.

    Examples
    --------
    >>> method_status_out_errors("m", {"status_out": 1}, [])[0][:36]
    'm: status_out = 1 must be true or fa'
    >>> method_status_out_errors("m", {"status_out": True}, [])[0][:46]
    'm declares status_out = true, but no count ref'
    >>> m = {"status_out": True, "error_sentinel": "SIZE_MAX"}
    >>> method_status_out_errors("m", m, [])[0][-25:]
    'rows, or drop status_out.'
    >>> method_status_out_errors(
    ...     "m", {"status_out": True, "error_sentinel": "SIZE_MAX",
    ...           "status_errors": [{"status": "E", "error": "OSError"}]}, [])
    []
    """
    if "status_out" not in m:
        return []
    value = m["status_out"]
    if not isinstance(value, bool):
        return [
            f"{where}: status_out = {value!r} must be true or false: it "
            "says whether the C function takes an `int *status` naming why "
            "it refused. Write `status_out = true`, or drop the key."
        ]
    if not value:
        return []
    if handle or truthy(m.get("status_return")):
        return [
            f"{where} declares status_out = true, but its status is its "
            "return value: `status_errors` rows already match the non-zero "
            "`int` it returns. Drop status_out."
        ]
    if not any(is_set(m, k) for k in COUNT_REFUSALS):
        return [
            f"{where} declares status_out = true, but no count refusal: "
            "the `int *status` the C function writes is read only when "
            "its returned count is refused, and nothing here refuses one. "
            "Declare error_sentinel, error_negative, error_on_empty or "
            "short_count, or drop status_out."
        ]
    if "status" in params:
        return [
            f"{where} declares status_out = true and a parameter named "
            "`status`; jm appends `int *status` itself. Rename the "
            "parameter."
        ]
    # The converse of a table with no status to read (`_borrow.why_not`):
    # a status with no table changes only the C signature, and the binding
    # reads it into nothing.
    if not m.get("status_errors"):
        return [
            f"{where} declares status_out = true, but no `status_errors` "
            "rows: the code the C function writes to `int *status` picks "
            "a row, and there is none to pick. Declare `status_errors` "
            "rows, or drop status_out."
        ]
    return []


def method_why(m: dict) -> str:
    """The C local a method's refusal sentence is in, or ``""`` (gh-2574).

    `WHY_LOCAL` when the method declares ``why = true``: its kernel takes a
    trailing `WHY_C_PARAM` and the binding passes `WHY_C_ARG`. The *why*
    every refusal emitter takes -- `_rc_raise_c`, `empty_raise_c`,
    `_borrow.status_switch_c` -- so one answer decides whether the kernel
    is handed the pointer and whether the raise reads it. An object
    method, a view's and a ``kind = "handle"`` method (gh-2407) read it
    alike. Only ``True`` counts: a function name is the natural wrong
    guess and is refused at load (gh-1722). A name belongs in ``why_fn``
    (gh-3208), whose answer lands in the same local; `method_why_arg` is
    what the kernel is called with.

    Examples
    --------
    >>> method_why({"name": "m", "why": True})
    '_why'
    >>> method_why({"name": "m"})
    ''
    """
    return WHY_LOCAL if truthy(m.get("why")) or why_fn(m) else ""


def method_why_arg(m: dict) -> str:
    """`WHY_LOCAL` when the kernel itself takes the pointer, or ``""``.

    >>> method_why_arg({"why": True}), method_why_arg({"why_fn": "f"})
    ('_why', '')
    """
    return WHY_LOCAL if truthy(m.get("why")) else ""


def method_why_read(m: dict, *, handle: bool = False) -> bool:
    """Whether method *m*'s binding RAISES on a refusal, so a ``why``
    sentence would be read (gh-2574, gh-2407).

    The object face's refusals are `method_raises`'s -- ``status_return``
    (with its ``status_errors`` rows), ``error_negative``,
    ``error_on_empty``, ``error_sentinel`` -- plus a ``borrow``, whose NULL
    always raises unless ``none_on_empty`` makes it an answer and no
    ``status_errors`` row raises first. A handle method's are
    `handle_declared_raise`'s. Anywhere else the pointer would be passed to
    C and read by nobody, gh-1232's silent key, so ``why`` is refused there
    (as a function's ``why`` without ``check_return`` is, gh-1706).

    Examples
    --------
    >>> method_why_read({"name": "m", "status_return": True})
    True
    >>> method_why_read({"name": "m", "borrow": True, "none_on_empty": True})
    False
    >>> method_why_read({"name": "m", "fn": "f", "error": "OSError"},
    ...                 handle=True)
    True
    """
    if handle:
        return handle_declared_raise(m) is not None
    if method_raises(m):
        return True
    rows = bool(m.get("status_fn") and m.get("status_errors"))
    return bool(
        truthy(m.get("borrow"))
        and (not truthy(m.get("none_on_empty")) or rows)
    )


def method_why_errors(
    where: str, m: dict, params: "list[str]", *, handle: bool = False
) -> "list[str]":
    """Why method *m*'s ``why`` cannot be generated, or ``[]`` (gh-2574).

    The three refusals gh-1706 gives a module function's ``why`` and
    gh-2552 a constructor's ``create_why``, for a method: a value that is
    not a bool (gh-1722 -- a function NAME is the natural wrong guess, and
    a string is truthy), no refusal for the sentence to be raised by
    (`method_why_read`), and a parameter named ``why``, which would collide
    with the one jm appends. *params* are the names the C function takes
    -- an inherited or grouped param's included. Asked by the manifest's
    load (`_config`) for every object, view and handle method, and by
    ``jm method`` before it writes; *handle* reads *m* in the ``kind =
    "handle"`` vocabulary (gh-2407).

    Examples
    --------
    >>> method_why_errors("m", {"why": "f"}, [])[0][:30]
    "m: why = 'f' must be true or f"
    >>> method_why_errors("m", {"why": True}, [])[0][:40]
    'm declares why = true, but its binding r'
    >>> method_why_errors("m", {"why": True, "status_return": True}, ["why"])
    ['m declares why = true and a parameter named `why`; jm appends `const \
char **why` itself. Rename the parameter.']
    >>> method_why_errors("m", {"status_return": True}, ["why"])
    []
    """
    if "why" not in m:
        return []
    value = m["why"]
    if not isinstance(value, bool):
        return [
            f"{where}: why = {value!r} must be true or false: it says "
            "whether the C function takes a trailing `const char **why`. "
            "Write `why = true`, or drop the key."
        ]
    if not value:
        return []
    if not method_why_read(m, handle=handle):
        how = (
            "`error` over an int `returns`, or status_return"
            if handle
            else "status_return, error_negative, error_on_empty, "
            "error_sentinel or short_count, or a borrow whose NULL raises"
        )
        return [
            f"{where} declares why = true, but its binding raises on no "
            "refusal: the sentence the C function writes to "
            "`const char **why` is raised when the call is refused, and "
            f"nothing here refuses. Declare the refusal ({how}), or drop "
            "why."
        ]
    if "why" in params:
        return [
            f"{where} declares why = true and a parameter named `why`; jm "
            "appends `const char **why` itself. Rename the parameter."
        ]
    return []


def reason_raise_c(
    fallback: str, why: str = "", indent: int = 8, category: str = "ValueError"
) -> str:
    """The raise for a C refusal that may carry its reason (gh-1706).

    The one emitter for "raise the C function's own sentence when it gave
    one, and jm's generic text when it did not". Every generated call site
    that turns a C refusal into an exception and can know why goes through
    here: a module function declared ``why = true`` (its status and its
    zero-count refusal), a composer's JSON factory under ``from_json_why`` /
    ``from_file_why``, and the composer bridge's ``bridge_error_fn``
    (gh-1307), which had the only copy before this and is the precedent for
    the category: a reason names a refused INPUT, so it is raised as
    ``ValueError`` -- the class gh-482 gave a refused ``create()``. With no
    reason the site's own generic raise is unchanged, so a refusal with
    nothing to say still reads the way it always did.

    Two copies of this is the peer drift jm keeps finding: a fix to the
    message or the category reaching one call site and not the other.

    Parameters
    ----------
    fallback : str
        The site's generic raise statement, unindented, newline-terminated.
        Continuation lines keep their indentation relative to the first.
    why : str, optional
        The C expression holding the reason -- a ``const char *`` that is
        NULL when the function gave none. Empty means the site has no reason
        to carry, and *fallback* is returned alone, byte-identical to what
        the site emitted before gh-1706.
    indent : int, optional
        Column of the ``if``, or of *fallback* when there is no *why*.
    category : str, optional
        The exception the reason is raised as. ``ValueError`` -- a reason
        names a refused input -- unless a declared table already chose the
        class for this refusal: a function's ``status_errors`` row picks the
        TYPE and the sentence is still the TEXT (gh-1614).

    Examples
    --------
    >>> fb = 'PyErr_SetString(PyExc_OSError, "f failed");\\n'
    >>> print(reason_raise_c(fb, indent=4), end="")
        PyErr_SetString(PyExc_OSError, "f failed");
    >>> print(reason_raise_c(fb, "_why", indent=4), end="")
        if (_why)
            PyErr_SetString(PyExc_ValueError, _why);
        else
            PyErr_SetString(PyExc_OSError, "f failed");
    """
    pad = " " * indent
    if not why:
        return textwrap.indent(fallback, pad)
    return (
        f"{pad}if ({why})\n"
        f"{pad}    PyErr_SetString(PyExc_{category}, {why});\n"
        f"{pad}else\n" + textwrap.indent(fallback, pad + "    ")
    )


#: The conversion a `format_raise_c` slot names for a C ``double`` (gh-1785).
#: Deliberately not a printf conversion: ``PyErr_Format`` formats through
#: ``PyUnicode_FromFormatV``, which has NO floating-point conversion, so
#: ``%g`` compiled and then raised ``SystemError: invalid format string``
#: on the error path instead of the declared exception. The value is
#: rendered by ``PyOS_double_to_string(v, 'r', 0, 0, NULL)`` -- Python's own
#: ``repr`` of the float, so ``0.1`` reads ``0.1`` and nothing is rounded to
#: six digits -- into a temporary that reaches the format as ``%s``.
DOUBLE_REPR = "repr(double)"

#: Every conversion ``PyUnicode_FromFormatV`` accepts that a slot may name
#: (besides `DOUBLE_REPR`). Checked when the raise is RENDERED, because
#: CPython checks it only when the raise FIRES -- and the error path is the
#: one least likely to run before a release (gh-1785).
_FROMFORMAT_CONVERSION = re.compile(r"%(?:(?:l|ll|z)?[diux]|[cspAURSV])")


#: A `{name}` slot in an author's message. Only a bare identifier in braces
#: counts, so any other brace in ordinary prose stays literal and needs no
#: escape of its own -- an author writing `{}` or `a {b c} d` means it.
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_]\w*)\}")


def placeholders(message: str) -> list[str]:
    """The ``{name}`` slots *message* references, in order, without repeats.

    Examples
    --------
    >>> placeholders("wait({n}) exceeds the capacity {capacity}")
    ['n', 'capacity']
    >>> placeholders("nothing to see")
    []
    >>> placeholders("100% full, {n} again and {n}")
    ['n']
    """
    seen: list[str] = []
    for name in _PLACEHOLDER_RE.findall(message):
        if name not in seen:
            seen.append(name)
    return seen


def format_raise_c(
    category: str,
    message: str,
    slots: "dict[str, tuple[str, str]]",
    indent: int = 8,
    ret: bool = True,
) -> str:
    """A raise whose message interpolates C values (gh-1426 C).

    The third member of the family `_rc_raise_c` and `empty_raise_c` belong
    to, and here for the same reason they are: everything from the raise
    inwards is one concept. This one exists because a *static* message
    cannot say the number that makes it useful -- "n can never be satisfied"
    sent someone to debug the producer, where "wait(1025) can never be
    satisfied: the ring holds 1024" would not have.

    **jm builds the format string; the author never supplies one.** Author
    prose has every ``%`` doubled, and the only conversions that survive are
    the ones inserted here for a resolved slot. Splicing author text *in* as
    the format is the hazard `_rc_raise_c` states at length: a ``%`` in
    ordinary prose ("100% full") becomes a live conversion with no argument
    behind it and ``PyErr_Format`` walks off the end of its varargs -- on the
    error path, which is the path least likely to be exercised before a
    release. Escaping rather than trusting is what makes an author's prose
    ordinary text again.

    With no slots referenced this delegates to `empty_raise_c`, so the simple
    case has exactly one spelling rather than a second one that happens to
    agree today.

    Parameters
    ----------
    category : str
        An `_config.ERROR_CATEGORIES` name, validated at declaration time.
    message : str
        The author's prose, with ``{name}`` slots.
    slots : dict
        ``name -> (conversion, argument expression)``, already resolved by
        the caller -- it is the caller that knows what is in scope at the
        point of the raise. Every name `placeholders` finds must be present;
        a missing one is refused at declaration time, not here. The
        conversion is one ``PyUnicode_FromFormatV`` accepts, or
        `DOUBLE_REPR` for a ``double``; any other raises here rather than
        ``SystemError`` in the generated binding.
    indent : int
        Column for the rendered literal's continuation lines.
    ret : bool
        Whether the raise ends in ``return NULL;`` -- as `empty_raise_c`.

    Examples
    --------
    >>> print(format_raise_c(
    ...     "ValueError",
    ...     "wait({n}) can never be satisfied: the ring holds {capacity}",
    ...     {"n": ("%lld", "(long long)n"),
    ...      "capacity": ("%lld", "(long long)ring_get_capacity(self->handle)")},
    ...     indent=8), end="")
            PyErr_Format(PyExc_ValueError,
            "wait(%lld) can never be satisfied: the ring holds %lld",
                         (long long)n,
                         (long long)ring_get_capacity(self->handle));
            return NULL;

    A ``double`` slot is rendered to text first and freed after the raise,
    on every path -- ``PyMem_Free(NULL)`` is a no-op. A rendering that fails
    has already set ``MemoryError``, so the declared raise is skipped rather
    than handed a NULL ``%s``. The block makes the temporaries declarations
    a ``case`` label may precede, and one statement an ``else`` may take:

    >>> print(format_raise_c(
    ...     "ValueError", "gain {g} is out of range, {g} again",
    ...     {"g": (DOUBLE_REPR, "(double)g")}, indent=8), end="")
            {
                char *_repr0 = PyOS_double_to_string(
                    (double)g, 'r', 0, 0, NULL);
                if (_repr0)
                    PyErr_Format(PyExc_ValueError,
            "gain %s is out of range, %s again",
                                 _repr0,
                                 _repr0);
                PyMem_Free(_repr0);
            }
            return NULL;
    """
    names = placeholders(message)
    if not names:
        return empty_raise_c(category, message, indent=indent, ret=ret)
    fmt, args, pos = "", [], 0
    #: name -> (C local, double expression), one per `DOUBLE_REPR` NAME, so
    #: a slot named twice is rendered and freed once.
    reprs: "dict[str, tuple[str, str]]" = {}
    for match in _PLACEHOLDER_RE.finditer(message):
        name = match.group(1)
        # Literal prose between slots: every `%` doubled, so it prints as
        # itself rather than consuming an argument that was never passed.
        fmt += message[pos : match.start()].replace("%", "%%")
        if name not in slots:
            # An invariant, not an author error: the declaration faces refuse
            # an out-of-scope slot with prose long before this. Reaching here
            # means a RENDER path was not given the scope the declaration was
            # checked against -- measured, by dropping `properties` from the
            # module renderer, which produced a bare `KeyError: 'capacity'`
            # from inside this loop. A named failure says which caller.
            raise ValueError(
                f"format_raise_c: no slot for {{{name}}} in "
                f"{message!r}; in scope: {sorted(slots) or '(none)'}. "
                f"The caller resolved fewer slots than the declaration was "
                f"validated against."
            )
        conversion, expr = slots[name]
        if conversion == DOUBLE_REPR:
            if name not in reprs:
                reprs[name] = (f"_repr{len(reprs)}", expr)
            conversion, expr = "%s", reprs[name][0]
        elif not _FROMFORMAT_CONVERSION.fullmatch(conversion):
            # jm's bug, never the author's -- a slot's conversion comes from
            # `_borrow._SLOT_CONVERSIONS` -- so it tracebacks rather than
            # reading as a `Refusal` (gh-1777).
            raise RuntimeError(
                f"format_raise_c: {{{name}}} in {message!r} names the "
                f"conversion {conversion!r}, which PyErr_Format does not "
                f"accept -- the raise would be SystemError when it fires. "
                f"A double slot is DOUBLE_REPR."
            )
        fmt += conversion
        args.append(expr)
        pos = match.end()
    fmt += message[pos:].replace("%", "%%")
    tail = "        return NULL;\n" if ret else ""
    if not reprs:
        # Aligned under the open paren, as `_rc_raise_c`'s own varargs are.
        pad = " " * len("        PyErr_Format(")
        joined = f",\n{pad}".join(args)
        return (
            f"        PyErr_Format(PyExc_{category},\n"
            f"{_c_string_literal(fmt, indent)},\n"
            f"{pad}{joined});\n" + tail
        )
    temps = "".join(
        f"            char *{local} = PyOS_double_to_string(\n"
        f"                {expr}, 'r', 0, 0, NULL);\n"
        for local, expr in reprs.values()
    )
    ready = " && ".join(local for local, _ in reprs.values())
    pad = " " * len("                PyErr_Format(")
    joined = f",\n{pad}".join(args)
    frees = "".join(
        f"            PyMem_Free({local});\n" for local, _ in reprs.values()
    )
    return (
        "        {\n"
        + temps
        + f"            if ({ready})\n"
        + f"                PyErr_Format(PyExc_{category},\n"
        + f"{_c_string_literal(fmt, indent)},\n"
        + f"{pad}{joined});\n"
        + frees
        + "        }\n"
        + tail
    )


def _raise_pair(m: dict, subject: str) -> "tuple[str, str]":
    """``(category, message)`` from the ``error`` / ``error_message`` pair.

    The shared half of `declared_raise` and `handle_declared_raise`: the two
    faces disagree about *which* keys mean "a failing return raises", and
    agree completely about what it raises once they have decided. Splitting
    the agreement out is what stops the undeclared defaults — ``ValueError``,
    and ``"<subject> failed"`` — from existing twice.

    *subject* names the thing that failed in the derived message. The object
    face uses the Python method name; a handle method uses its C ``fn``,
    which is the name a caller reading the traceback can grep for.
    """
    return (
        m.get("error") or "ValueError",
        m.get("error_message") or f"{subject} failed",
    )


def method_raises(m: dict) -> bool:
    """Whether method entry *m* declares a way its call is REFUSED.

    The one reading of "this method raises", for every reader: the emitter
    and both doc faces through `declared_raise`, `_method.run`'s refusal of
    an ``error`` / ``error_message`` with nothing to license it, and a
    view's ``error_message`` override, which may only reword a refusal the
    parent declares (gh-2498). Three copies of this key set existed until
    then, and a fourth way to raise would have reached whichever copy its
    author found.

    - ``error_negative``: a negative return is a refusal.
    - ``status_return``: gh-823 Ask D -- it raises too, so it may name the
      exception and carry the message.
    - ``error_on_empty``: gh-1159 -- a ``variable_output`` method has no
      status to carry, its one return IS the length, so this is how it says
      a zero-length result is a refusal rather than an empty answer. Left
      out, the keys were refused on the one shape whose purpose is to
      explain a refusal, and a binding that raised beside a ``.pyi`` that
      documented no exception was the gh-869 split.
    - ``error_sentinel``: gh-2012 -- the unsigned count's refusal value, for
      a kernel whose zero is a real answer. A signed count needs no line:
      it is ``error_negative`` over a ``variable_output`` count, the same
      key reached from a new shape.
    - ``short_count``: gh-3207 -- a count below the array input's length.

    Examples
    --------
    >>> method_raises({"name": "run"})
    False
    >>> method_raises({"name": "run", "error_sentinel": "SIZE_MAX"})
    True
    """
    return bool(
        truthy(m.get("error_negative"))
        or truthy(m.get("status_return"))
        or truthy(m.get("error_on_empty"))
        or m.get("error_sentinel")
        or truthy(m.get("short_count"))
    )


def declared_raise(m: dict) -> "tuple[str, str] | None":
    """``(category, message)`` a declared method raises, or ``None``.

    The one reading of the ``status_return`` / ``error_negative`` / ``error``
    / ``error_message`` quartet. `_rc_raise_c` renders the raise from this
    pair and every doc face documents it from the same pair, so a member
    cannot advertise an exception class its binding does not use — which is
    gh-869 in the direction gh-864 did not cover.

    Returns ``None`` for a method whose binding translates no status into an
    exception. That is not "no exception at all": every wrapper still carries
    the ``RuntimeError "destroyed"`` liveness guard, which is jm's plumbing
    rather than the author's contract and is deliberately undocumented here.

    This is the **object** face's spelling. `handle_declared_raise` is the
    same question for a ``kind = "handle"`` method, which spells it
    differently; a bare ``error`` deliberately does not fire here, because
    the object side rejects that combination at declaration time and a
    hand-written manifest carrying it must not start advertising an exception
    its binding does not raise.

    Parameters
    ----------
    m : dict
        One ``[[<comp>.methods]]`` entry.

    Examples
    --------
    >>> declared_raise({"name": "close"}) is None
    True
    >>> declared_raise({"name": "close", "status_return": True})
    ('ValueError', 'close failed')
    >>> declared_raise({"name": "seek", "error_negative": True,
    ...                 "error": "OSError", "error_message": "bad offset"})
    ('OSError', 'bad offset')
    """
    if not method_raises(m):
        return None
    return _raise_pair(m, str(m.get("name", "")))


#: The C type a ``variable_output`` kernel returns its count in when the
#: manifest names none (gh-2012). Today's type, so a method that does not
#: declare `count_type` renders byte-identically to before the key existed.
DEFAULT_COUNT_TYPE = "size_t"


def count_type(m: dict) -> str:
    """The C type *m*'s kernel returns its output count in (gh-2012).

    ``return_type`` names the ELEMENT of a ``variable_output`` result, so the
    count needs a key of its own: ``count_type``, absent meaning
    `DEFAULT_COUNT_TYPE`. Read through here by every writer of the kernel's
    prototype -- the ``_core.h`` declaration, the ``_core.c`` stub and the
    binding's call -- so the three cannot name different types.

    Examples
    --------
    >>> count_type({"name": "interleave"})
    'size_t'
    >>> count_type({"name": "execute_ctrl", "count_type": "int64_t"})
    'int64_t'
    """
    return str(m.get("count_type") or DEFAULT_COUNT_TYPE)


def handle_declared_raise(m: dict) -> "tuple[str, str] | None":
    """`declared_raise` for a ``kind = "handle"`` module method (gh-1111).

    A handle method declares "a non-zero return is a failure" as ``error =
    "<category>"`` over an ``int`` ``returns``, or as ``status_return =
    true``, the object face's key and meaning (gh-2186). The second is the
    one an array-argument method needs: there jm reads the C return as a
    count unless the author says it is a status, and `_handle._emit_method`
    refuses an ``error`` it has no status to check against. So the trigger
    is wider than ``error`` alone and the rest is shared: the category and
    the message come from `_raise_pair`, the same one the object face reads,
    so ``status_return`` with no ``error`` raises ``ValueError`` here too.

    It exists because those keys were accepted on both faces and honoured on
    one. The binding here spliced the C ``fn`` straight into the
    ``PyErr_Format`` format string and dropped ``error_message`` entirely,
    and the stub emitted no ``Raises`` section at all — so the shape most
    likely to need the documentation (a drain, a flush, a close over a file
    or a socket) was the shape that did not get it.

    Examples
    --------
    >>> handle_declared_raise({"name": "drain", "fn": "sink_drain"}) is None
    True
    >>> handle_declared_raise({"name": "drain", "fn": "sink_drain",
    ...                        "returns": "int", "error": "OSError"})
    ('OSError', 'sink_drain failed')
    >>> handle_declared_raise({"name": "drain", "fn": "sink_drain",
    ...                        "returns": "int", "error": "OSError",
    ...                        "error_message": "budget ran out"})
    ('OSError', 'budget ran out')
    >>> handle_declared_raise({"name": "send", "fn": "sink_send",
    ...                        "returns": "int", "status_return": True})
    ('ValueError', 'sink_send failed')
    """
    if not (m.get("error") or truthy(m.get("status_return"))):
        return None
    return _raise_pair(m, str(m.get("fn") or m.get("name", "")))


def property_declared_raise(p: dict, setter: str) -> "tuple[str, str] | None":
    """`declared_raise` for a writable property's setter (gh-2182).

    The trigger is ``error`` alone, as on a handle method: a setter has no
    other use for its C return, so declaring the exception IS declaring that
    a non-zero return refuses the value. Without it the setter discards the
    return -- the binding a property had before this key existed -- and an
    assignment the core refused succeeded silently while the property kept
    reading its old value.

    *setter* is the C function the binding calls, `_csym.property_setter`.
    It names the failure in the derived message for the reason
    `handle_declared_raise` uses ``fn``: it is what a caller reading the
    traceback can grep for, where the Python name would read ``alpha
    failed``.

    `validate_property_error` refuses ``error`` wherever there is no C
    setter call to check, so a pair here is always a pair the binding
    raises with.

    Examples
    --------
    >>> property_declared_raise({"name": "alpha"}, "acc_set_alpha") is None
    True
    >>> property_declared_raise({"name": "alpha", "writable": True,
    ...                          "error": "ValueError"}, "acc_set_alpha")
    ('ValueError', 'acc_set_alpha failed')

    Under ``getter_status`` (gh-2538) on a read-only property the pair is
    the GETTER's, read by `property_getter_raise`, and there is no setter:

    >>> property_declared_raise({"name": "eta", "getter_status": True,
    ...                          "error": "AttributeError"}, "") is None
    True

    On a writable one it stays the setter's, and the getter's failure has
    its own pair, ``getter_error`` / ``getter_error_message`` (gh-2543).
    """
    if not p.get("error"):
        return None
    if truthy(p.get("getter_status")) and not truthy(p.get("writable")):
        return None
    return _raise_pair(p, setter)


def setter_call_c(
    call: str,
    pair: "tuple[str, str] | None",
    *,
    pad: int = 4,
    fail: str = "return -1;",
) -> str:
    """The statement a binding calls a C setter with, testing it if declared.

    *pair* is `property_declared_raise`'s answer for the row. ``None`` keeps
    the bare call -- the render every setter had before it could refuse.
    With a pair, the ``int`` the setter returns is tested against 0 and a
    non-zero one raises through `_rc_raise_c`, the emitter every
    status-checking member uses. One emitter for every face that calls a C
    setter: an object property (gh-2182), a handle getter field's
    ``writable_fn``, a capsule module's property and a composer setting's
    ``setter_fn`` (gh-2214), three of which discarded the return.

    *fail* leaves the function once the exception is set: a setter slot or
    an ``initproc`` returns ``int`` (``return -1;``); a capsule module's
    setter is a free function returning ``PyObject *`` (``return NULL;``).
    *pad* is the column of the call.

    Examples
    --------
    >>> print(setter_call_c("acc_set_a(s, v)", None), end="")
        acc_set_a(s, v);
    >>> print(setter_call_c("acc_set_a(s, v)", ("ValueError", "bad a")),
    ...       end="")
        int _rc = acc_set_a(s, v);
        if (_rc != 0) {
            PyErr_Format(PyExc_ValueError, "%s (rc=%lld)",
                         "bad a",
                         (long long)_rc);
            return -1;
        }
    """
    at = " " * pad
    if pair is None:
        return f"{at}{call};\n"
    return (
        f"{at}int _rc = {call};\n"
        f"{at}if (_rc != 0) {{\n"
        + _rc_raise_c(*pair, indent=pad + 17, pad=pad + 4, fail=fail)
        + f"{at}}}\n"
    )


def property_getter_raise(p: dict, getter: str) -> "tuple[str, str] | None":
    """What a failing getter raises, for ``getter_status = true`` (gh-2538).

    A read-only property whose value does not exist in every configuration
    of its object -- doppler's search-only ``eta`` on a map-flavoured
    correlator -- had no way to say so: the C getter returned the value, so
    the absent case read as ``NaN`` or ``0``, which looks like a
    measurement. ``getter_status`` makes the getter return an ``int``
    status and write the value through an out-pointer; a non-zero status
    raises this pair instead of returning a value.

    The trigger is ``getter_status`` alone, as ``status_return`` is a
    method's: ``error`` and ``error_message`` only name and word the
    exception, through the shared `_raise_pair`, so an undeclared ``error``
    raises ``ValueError`` and the derived message names *getter*, the C
    function a reader of the traceback can grep for.

    `validate_property_error` refuses ``getter_status`` wherever there is no
    C getter call to test, so a pair here is always one the binding raises.

    On a WRITABLE property ``error`` / ``error_message`` are the setter's
    (gh-2182), so the getter's failure is named by its own pair,
    ``getter_error`` / ``getter_error_message`` (gh-2543), which
    `validate_property_error` requires there and refuses anywhere else.
    *getter* is `_csym.status_reader` of the row: the getter, or a buffer
    view's ``<stem>_<prop>_status``.

    Examples
    --------
    >>> property_getter_raise({"name": "eta"}, "cor_get_eta") is None
    True
    >>> property_getter_raise({"name": "eta", "getter_status": True},
    ...                       "cor_get_eta")
    ('ValueError', 'cor_get_eta failed')
    >>> property_getter_raise({"name": "eta", "getter_status": True,
    ...                        "error": "AttributeError",
    ...                        "error_message": "eta is search-only"},
    ...                       "cor_get_eta")
    ('AttributeError', 'eta is search-only')
    >>> property_getter_raise({"name": "k", "writable": True,
    ...                        "getter_status": True, "error": "ValueError",
    ...                        "getter_error": "AttributeError"},
    ...                       "cor_get_k")
    ('AttributeError', 'cor_get_k failed')
    """
    if not truthy(p.get("getter_status")):
        return None
    if truthy(p.get("writable")):
        return _raise_pair(
            {
                "error": p.get("getter_error"),
                "error_message": p.get("getter_error_message"),
            },
            getter,
        )
    return _raise_pair(p, getter)


def getter_prototype(p: dict, getter: str, csym: str, ctype: str) -> str:
    """The C prototype of plain property *p*'s getter, without its ``;``.

    One answer for every writer of the declaration -- the ``_core.h`` a new
    scaffold renders (`make_properties_ctx`) and the prototype `jm property`
    and `apply` inject (`_property.plain_accessor_decls`) -- so the
    declaration and the binding that calls it cannot disagree. Without
    ``getter_status`` the getter returns the value; with it (gh-2538) it
    returns an ``int`` status and writes the value through *out*.

    Examples
    --------
    >>> getter_prototype({"name": "eta"}, "cor_get_eta", "cor", "double")
    'double cor_get_eta(const cor_state_t *state)'
    >>> getter_prototype({"name": "eta", "getter_status": True},
    ...                  "cor_get_eta", "cor", "double")
    'int cor_get_eta(const cor_state_t *state, double *out)'

    A buffer view (``buf_field``) has no getter: under ``getter_status``
    (gh-2543) *getter* is its status function (`_csym.status_reader`),
    which only answers whether the view exists -- the binding reads the
    buffer member itself.

    >>> getter_prototype({"name": "c", "getter_status": True,
    ...                   "buf_field": "corr"}, "cor_c_status", "cor",
    ...                  "double[]")
    'int cor_c_status(const cor_state_t *state)'
    """
    if truthy(p.get("getter_status")) and p.get("buf_field"):
        return f"int {getter}(const {csym}_state_t *state)"
    if truthy(p.get("getter_status")):
        return f"int {getter}(const {csym}_state_t *state, {ctype} *out)"
    return f"{ctype} {getter}(const {csym}_state_t *state)"


def setter_return_type(p: dict) -> str:
    """The C type property *p*'s setter returns: ``int`` when it may refuse.

    Read by every writer of the setter's prototype -- the ``_core.h``
    declaration and the stub `jm property` appends -- so the prototype and
    the binding that tests the return cannot disagree (gh-2182). A
    property declaring no ``error`` keeps ``void``, so its render is the
    one it had before the key existed.

    Examples
    --------
    >>> setter_return_type({"name": "alpha", "writable": True})
    'void'
    >>> setter_return_type({"name": "alpha", "writable": True,
    ...                     "error": "ValueError"})
    'int'
    """
    return "int" if property_declared_raise(p, "") else "void"


def property_raises_doc(
    p: dict, setter: str, getter: str = ""
) -> "list[tuple[str, str]]":
    """The ``raises=`` argument for a refusing property's two doc faces.

    `raises_doc`'s reading for a property, built from the same pair
    `property_declared_raise` hands the binding, so the documented class is
    the class the setter raises. The sentence says *assignment* because a
    property's docstring documents the getter too, and only the setter
    raises.

    Under ``getter_status`` (gh-2538) it is the READ that raises, from the
    pair `property_getter_raise` hands the getter's binding, and the
    sentence says so, naming *getter*:

    >>> cat, desc = property_raises_doc(
    ...     {"name": "eta", "getter_status": True, "error": "AttributeError",
    ...      "error_message": "eta is search-only"}, "cor_set_eta",
    ...     "cor_get_eta")[0]
    >>> cat
    'AttributeError'
    >>> desc.startswith("On read, if ``cor_get_eta`` returns non-zero")
    True

    A writable property declaring both (gh-2543) documents both, the read
    first:

    >>> [c for c, _ in property_raises_doc(
    ...     {"name": "k", "writable": True, "getter_status": True,
    ...      "getter_error": "AttributeError", "error": "ValueError"},
    ...     "cor_set_k", "cor_get_k")]
    ['AttributeError', 'ValueError']

    Examples
    --------
    >>> property_raises_doc({"name": "alpha"}, "acc_set_alpha")
    []
    >>> cat, desc = property_raises_doc(
    ...     {"name": "alpha", "writable": True, "error": "ValueError",
    ...      "error_message": "alpha must lie in (0, 1]"}, "acc_set_alpha")[0]
    >>> cat
    'ValueError'
    >>> desc.startswith("On assignment, if ``acc_set_alpha`` refuses")
    True
    """
    out: list[tuple[str, str]] = []
    got = property_getter_raise(p, getter)
    if got is not None:
        category, message = got
        # gh-2543: a buffer view's status function writes nothing; it only
        # says whether there is a view to build.
        what = (
            "before the view is built"
            if p.get("buf_field")
            else "instead of writing a value"
        )
        out.append(
            (
                category,
                f"On read, if ``{getter}`` returns non-zero {what}. The "
                f"exception message is ``{message}``, with the return code "
                f"appended.",
            )
        )
    pair = property_declared_raise(p, setter)
    if pair is not None:
        category, message = pair
        out.append(
            (
                category,
                f"On assignment, if ``{setter}`` refuses the value by "
                f"returning non-zero. The exception message is "
                f"``{message}``, with the return code appended.",
            )
        )
    return out


def raises_doc(m: dict, *, handle: bool = False) -> "list[tuple[str, str]]":
    """The ``raises=`` argument for a declared method's two doc faces.

    Built from `declared_raise`, so the documented class is by construction
    the class `_rc_raise_c` emits. The description quotes the author's own
    message because that is what a caller sees at the REPL, and states which
    return codes fail — the two shapes disagree there, and a reader cannot
    tell them apart from the signature.

    Parameters
    ----------
    m : dict
        One method entry.
    handle : bool, optional
        Read *m* with `handle_declared_raise` instead — the ``kind =
        "handle"`` spelling (gh-1111). The flag answers exactly one question,
        which declaration vocabulary *m* is written in; everything downstream
        of the pair is identical, which is the point of routing both here.

    Examples
    --------
    >>> raises_doc({"name": "write"})
    []
    >>> cat, desc = raises_doc({"name": "write", "status_return": True,
    ...                         "error_message": "short write"})[0]
    >>> cat
    'ValueError'
    >>> desc.startswith('If the C call returns a non-zero status.')
    True
    >>> raises_doc({"name": "drain", "fn": "sink_drain", "returns": "int",
    ...             "error": "OSError"}, handle=True)[0][0]
    'OSError'

    Under ``why = true`` (gh-2574, gh-2407) every entry says the text is
    the sentence the C call wrote, and the declared message only when it
    wrote none -- `said`, the one wording.

    >>> raises_doc({"name": "w", "status_return": True, "why": True,
    ...             "error_message": "short write"})[0][1].split(". ")[1]
    'The exception message is the reason the C call gives, or ``short \
write``, with the return code appended (gh-869), when it gives none.'
    """
    pair = handle_declared_raise(m) if handle else declared_raise(m)
    if pair is None:
        return []
    category, message = pair
    why = bool(method_why(m))
    # gh-2012: a `variable_output` method may declare its zero refusal AND a
    # negative code or a sentinel, and each is its own condition with its own
    # message shape -- `(rc=N)` is appended to one and not the other. One
    # entry per condition the binding tests, in the order it tests them, so
    # the documentation is a list of what raises rather than a sentence
    # trying to hold three.
    out: "list[tuple[str, str]]" = []
    if truthy(m.get("error_negative")):
        out.append(
            (
                category,
                "If the C call returns a negative value. The exception "
                f"message is {said(message, why, rc=True)}.",
            )
        )
    if m.get("error_sentinel"):
        out.append(
            (
                category,
                f"If the C call returns ``{m['error_sentinel']}``, its "
                "refusal value, in place of a count. The exception message "
                f"is {said(message, why)}.",
            )
        )
    if truthy(m.get("short_count")):
        out.append(
            (
                category,
                "If the C call takes fewer elements than "
                f"`{short_count_input(m)}` holds. The exception message is "
                f"{said(message + ': took N of M', why)}.",
            )
        )
    # gh-1159: a refusal is not a status, and saying so matters. This text is
    # what a caller reads at the REPL and in the `.pyi`, and the
    # `status_return` sentence -- "returns a non-zero status ... with the
    # return code appended" -- is wrong twice for an empty result: the value
    # checked is a LENGTH, and there is no code to append, because it is zero
    # by construction. A generated docstring that describes a mechanism the
    # binding does not have is the gh-869 split wearing the other face.
    if truthy(m.get("error_on_empty")):
        out.append(
            (
                category,
                f"If the C call writes no output. Its return value is a "
                f"count, so a zero-length result is a REFUSAL rather than an "
                "empty answer. The exception message is "
                f"{said(message, why)}.",
            )
        )
    rows = list(m.get("status_errors") or [])
    subject = str(m.get("fn") if handle else m.get("name", ""))
    if out:
        out = [(cat, text + errno_note(m)) for cat, text in out]
        # gh-2584: under `status_out` a refused count's cause picks a row,
        # which raises ahead of the declared class -- so each row is
        # documented first, as on a status method, and the entries above
        # cover a cause no row names.
        if method_status(m):
            return (
                status_rows_raises_doc(rows, subject, why, refused=True) + out
            )
        return out
    # gh-2470: a declared row raises ahead of the blanket class, so each is
    # documented first and the blanket entry says it covers the rest.
    return status_rows_raises_doc(rows, subject, why) + [
        (
            category,
            f"If the C call returns "
            f"{'any other' if rows else 'a'} non-zero status. The exception "
            f"message is {said(message, why, rc=True)}.{errno_note(m)}",
        )
    ]


def said(message: str, why: bool, *, rc: bool = False) -> str:
    """What a ``Raises`` entry says the exception text is.

    *message* quoted, with ``(rc=N)`` noted when *rc*; under a method's
    ``why`` (gh-2574) the C call's own sentence first, and *message* only
    when it gave none -- the order `reason_raise_c` tests them in. The
    constructor's wording (`create_raises_doc`), for a call.

    Examples
    --------
    >>> said("bad", False)
    '``bad``'
    >>> said("bad", True)
    'the reason the C call gives, or ``bad`` when it gives none'
    """
    text = f"``{message}``" + (
        ", with the return code appended (gh-869)" if rc else ""
    )
    if not why:
        return text
    return (
        f"the reason the C call gives, or {text}"
        + (", " if rc else " ")
        + "when it gives none"
    )


def status_row_message(row: dict, name: str) -> str:
    """The text a ``status_errors`` row raises with (gh-1418, gh-2470).

    The row's own ``message`` when it declares one, else ``<name> failed
    (<STATUS>)``. One reading for the emitter (`_borrow.status_cases_c`)
    and the ``Raises`` section (`status_rows_raises_doc`), so the text a
    caller reads in the docs is the text the binding raises.

    Examples
    --------
    >>> status_row_message({"status": "E_NOMEM", "error": "MemoryError"}, "f")
    'f failed (E_NOMEM)'
    >>> status_row_message({"status": "E", "error": "OSError",
    ...                     "message": " gone "}, "f")
    'gone'
    """
    message = str(row.get("message", "") or "").strip()
    return message or f"{name} failed ({row['status']})"


def status_rows_raises_doc(
    rows: "list[dict]", name: str, why: bool = False, *, refused: bool = False
) -> "list[tuple[str, str]]":
    """One ``Raises`` entry per ``status_errors`` row (gh-2470).

    The rows are rendered by `_borrow.status_cases_c`; this documents the
    same rows, in the same order, with the message that emitter falls back
    to when a row declares none -- so the class and the text a caller reads
    in the ``.pyi`` are the ones the binding raises.

    Examples
    --------
    >>> status_rows_raises_doc(
    ...     [{"status": "DP_ERR_MEMORY", "error": "MemoryError"}], "set_freq")
    [('MemoryError', 'If the C call returns ``DP_ERR_MEMORY``. The exception \
message is ``set_freq failed (DP_ERR_MEMORY)``.')]
    >>> status_rows_raises_doc([], "set_freq")
    []

    *refused* is a ``status_out`` count method's table (gh-2584): the row
    matches the cause the C call wrote to ``*status`` when it refused, not
    a value it returned.

    >>> status_rows_raises_doc([{"status": "E_NOMEM", "error": "MemoryError"}],
    ...                        "f", refused=True)[0][1][:58]
    'If the C call refuses and reports ``E_NOMEM`` in ``*status'
    """
    out: "list[tuple[str, str]]" = []
    for row in rows:
        status = str(row.get("status", ""))
        message = status_row_message(row, name)
        out.append(
            (
                str(row.get("error", "")),
                (
                    f"If the C call refuses and reports ``{status}`` in "
                    "``*status``."
                    if refused
                    else f"If the C call returns ``{status}``."
                )
                + f" The exception message is {said(message, why)}.",
            )
        )
    return out


def empty_is_none(m: dict) -> bool:
    """Whether *m*'s binding answers ``None`` for an empty result (gh-2183).

    The one reading of ``none_on_empty``, the sibling `declared_raise` gives
    ``error_on_empty``. The binding's empty-result branches emit
    ``Py_RETURN_NONE`` when this is true, every return annotation -- both
    ``.pyi`` producers and the runtime synopsis line -- adds ``| None``
    through `optional_ann`, and both ``Returns`` sections say when through
    `empty_is_none_doc`. One answer for all of them, so a stub cannot
    promise an array the binding may not return.

    That is what gh-2183 was: the borrow route asked the key at its own
    annotation, the ``variable_output`` route never did, and doppler's nine
    readouts were stubbed ``-> NDArray[np.float32]`` above a binding that
    returns ``None`` on both its allocating and its ``out=`` path. A type
    checker then accepted ``x.value().shape`` and rejected
    ``if x.value() is None`` -- the opposite of what the binding does.

    Two routes read the key, and they are the two this answers ``True`` for:

    * a ``variable_output`` result, when the kernel's count is zero -- on
      the allocating route and the ``out=`` route alike;
    * a ``borrow``, when the kernel lends ``NULL`` and no ``status_errors``
      row raises first (gh-1418).

    A ``batch`` method is dispatched ahead of both and is 1:1, so it has no
    empty result to read; the key is inert there, as on every other shape,
    and the answer is ``False`` so that no face advertises a ``None`` the
    binding never returns.

    Parameters
    ----------
    m : dict
        One ``[[<comp>.methods]]`` entry.

    Examples
    --------
    >>> empty_is_none({"name": "value", "variable_output": True,
    ...                "none_on_empty": True})
    True
    >>> empty_is_none({"name": "peek", "borrow": True, "none_on_empty": True})
    True
    >>> empty_is_none({"name": "value", "variable_output": True})
    False
    >>> empty_is_none({"name": "gain", "none_on_empty": True})
    False
    >>> empty_is_none({"name": "run", "batch": True, "variable_output": True,
    ...                "none_on_empty": True})
    False
    """
    if not truthy(m.get("none_on_empty")) or truthy(m.get("batch")):
        return False
    # Deferred: `_borrow` imports this module for its raise emitters.
    from .._borrow import is_borrow

    return truthy(m.get("variable_output")) or is_borrow(m)


def optional_ann(m: dict, ann: str) -> str:
    """*ann*, made optional when *m*'s binding can return ``None``.

    Every face that annotates a method's return spells the optional form
    through here, from `empty_is_none` -- the ``.pyi`` producers and the
    runtime synopsis line alike (gh-2183).

    Examples
    --------
    >>> optional_ann({"name": "peek", "borrow": True, "none_on_empty": True},
    ...              "NDArray[np.complex64]")
    'NDArray[np.complex64] | None'
    >>> optional_ann({"name": "peek", "borrow": True}, "ndarray")
    'ndarray'
    """
    return f"{ann} | None" if empty_is_none(m) else ann


def fixed_result_parts(m: dict) -> "list[tuple[str, str]]":
    """The values a fixed-output method returns, in order, as ``(kind, C)``.

    gh-2250. A fixed-output binding (`_method.result_shape` ``"fixed"``,
    not a borrow) hands back:

    - its kernel's return -- unless ``status_return`` claims that int as a
      status, or ``out_type`` replaces it with the fresh array the kernel
      fills (``("array", <out_type>)``);
    - then one value per ``multi_output`` entry (gh-600).

    One value is returned bare; several as a tuple; none (a status alone)
    as ``None``. The binding builds exactly this list, and both ``.pyi``
    producers and the runtime synopsis annotate it (`fixed_result_ann`), so
    the three cannot disagree. They did: a ``multi_output`` method returned
    a tuple, its ``.pyi`` said the scalar and its ``__doc__`` an ndarray,
    and ``status_return`` beside either form did not compile.

    Examples
    --------
    >>> fixed_result_parts({"name": "m", "return_type": "float"})
    [('scalar', 'float')]
    >>> fixed_result_parts({"name": "m", "return_type": "int",
    ...                     "status_return": True, "multi_output": ["double"]})
    [('scalar', 'double')]
    >>> fixed_result_parts({"name": "m", "return_type": "void",
    ...                     "out_type": "float", "multi_output": ["int"]})
    [('array', 'float'), ('scalar', 'int')]
    >>> fixed_result_parts({"name": "m", "return_type": "int",
    ...                     "status_return": True})
    []
    """
    out_type = m.get("out_type")
    parts: "list[tuple[str, str]]" = []
    if out_type:
        parts.append(("array", str(out_type)))
    elif not truthy(m.get("status_return")):
        parts.append(("scalar", str(m.get("return_type") or "float _Complex")))
    parts += [("scalar", str(rt)) for rt in m.get("multi_output") or []]
    return parts


def fixed_result_ann(m: dict, scalar, array) -> str:
    """The return annotation of a fixed-output method's result (gh-2250).

    *scalar* and *array* spell one C type as a scalar and as an ndarray of
    it -- each face passes its own (`str` vs ``NDArray[...]`` spellings
    differ by face), and the SHAPE comes from `fixed_result_parts`, the
    list the binding builds.

    Examples
    --------
    >>> ann = fixed_result_ann(
    ...     {"name": "m", "return_type": "float", "multi_output": ["int"]},
    ...     lambda t: {"float": "float", "int": "int"}[t],
    ...     lambda t: "ndarray")
    >>> ann
    'tuple[float, int]'
    >>> fixed_result_ann({"name": "m", "return_type": "int",
    ...                   "status_return": True}, str, str)
    'None'
    """
    anns = [
        array(ct) if kind == "array" else scalar(ct)
        for kind, ct in fixed_result_parts(m)
    ]
    if not anns:
        return "None"
    return anns[0] if len(anns) == 1 else f"tuple[{', '.join(anns)}]"


def empty_is_none_doc(m: dict) -> str:
    """The ``Returns`` sentence saying when *m* returns ``None``, or ``""``.

    gh-2183: an optional annotation says THAT the call may return ``None``;
    this says WHEN, on both doc faces, from the one predicate the binding and
    the annotation read. It is appended to the ``Returns`` description --
    the header's ``@return`` or jm's fallback -- rather than replacing it,
    because the author's prose says what the value is and this says what
    the binding does when there is none.

    Examples
    --------
    >>> empty_is_none_doc({"name": "value", "variable_output": True,
    ...                    "none_on_empty": True})
    'None when the C call writes no output.'
    >>> empty_is_none_doc({"name": "peek", "borrow": True,
    ...                    "none_on_empty": True})
    'None when the C call lends nothing (returns NULL).'
    >>> empty_is_none_doc({"name": "peek", "borrow": True,
    ...                    "none_on_empty": True, "status_fn": "ring_why",
    ...                    "status_errors": [{"status": "RING_CLOSED",
    ...                                       "error": "EOFError"}]})
    'None when the C call lends nothing (returns NULL) and its status has no exception row.'
    >>> empty_is_none_doc({"name": "value", "variable_output": True})
    ''
    """
    if not empty_is_none(m):
        return ""
    from .._borrow import is_borrow, status_rows

    if not is_borrow(m):
        return "None when the C call writes no output."
    # gh-1418: a status with a row raises before the fallback is reached,
    # so with a table the None is the answer for the statuses it omits.
    return (
        "None when the C call lends nothing (returns NULL)"
        + (" and its status has no exception row" if status_rows(m) else "")
        + "."
    )


def create_raises_doc(
    category: str,
    message: str,
    why: bool = False,
    errno: "dict | None" = None,
) -> "list[tuple[str, str]]":
    """The ``raises=`` argument for a component's CLASS docstring (gh-805 §F).

    `raises_doc` is the per-method reading of the same question; this is the
    constructor's, from `create_error`/`create_error_message` (gh-482). Both
    exist because jm is the *only* thing that knows the answer: no header
    ``@throws`` can name the exception class jm chose, and no manifest author
    should have to restate it beside the declaration that already implies it.

    Only a **declared** failure is documented. An object with no
    ``create_error`` still raises ``MemoryError`` when ``create()`` returns
    NULL, and that is deliberately left out for the reason `declared_raise`
    leaves out the ``RuntimeError "destroyed"`` liveness guard: it is jm's
    plumbing rather than the author's contract, identical in every generated
    object, and documenting it everywhere would bury the one entry that is
    actually about this component.

    Parameters
    ----------
    category : str
        A name from `_config.ERROR_CATEGORIES`, or ``""`` when undeclared.
    message : str
        The declared exception text. This is quoted verbatim because it is
        what the caller sees at the REPL.
    why : bool, optional
        ``create_why`` (gh-2552): the constructor names its refusal, so the
        text is that sentence, and *message* only when it gives none.
    errno : dict, optional
        ``create_errno`` / ``create_filename`` in a method's spelling
        (gh-3208), for `errno_note`.

    Examples
    --------
    >>> create_raises_doc("", "")
    []
    >>> cat, desc = create_raises_doc("ValueError", "rate must be positive")[0]
    >>> cat
    'ValueError'
    >>> desc
    'If construction fails. The exception message is ``rate must be positive``.'
    >>> create_raises_doc("ValueError", "bad", why=True)[0][1]
    'If construction fails. The exception message is the reason the constructor gives, or ``bad`` when it gives none.'
    """
    if not category:
        return []
    text = (
        "the reason the constructor gives, or "
        f"``{message}`` when it gives none"
        if why
        else f"``{message}``"
    )
    return [
        (
            category,
            f"If construction fails. The exception message is {text}."
            + errno_note(errno or {}),
        )
    ]


# Characters that lex into a multi-character C operator with a neighbour of
# their own kind (`--`, `->`, `&&`, `<=`, ...). A space between two of them
# separates tokens, so `_c_squash` keeps it; anywhere else whitespace between
# tokens carries no meaning.
_OP_CHARS = frozenset("+-&|<>=!*/%^~.:")


def _c_squash(text: str) -> str:
    """*text* with every whitespace run that cannot separate tokens removed.

    A run between two word characters (``unsigned int``) or two operator
    characters (``a - -b`` is not ``a--b``) is kept as one space; every other
    run is dropped, so ``self->handle -> x`` and ``self->handle->x`` compare
    equal while two spellings that lex differently do not.

    Examples
    --------
    >>> _c_squash("  self->handle -> engine->x ")
    'self->handle->engine->x'
    >>> _c_squash("a - -b") == _c_squash("a--b")
    False
    >>> _c_squash("( a  &&  b )")
    '(a&&b)'
    """
    parts = text.split()
    out = parts[0] if parts else ""
    for part in parts[1:]:
        a, b = out[-1], part[0]
        word = (a.isalnum() or a == "_") and (b.isalnum() or b == "_")
        ops = a in _OP_CHARS and b in _OP_CHARS
        out += (" " if word or ops else "") + part
    return out


def _strip_outer_parens(text: str) -> str:
    """*text* without the parentheses that wrap all of it, at any depth.

    A pair is stripped only when the opening ``(`` at the start is closed by
    the ``)`` at the end: ``(a) || (b)`` starts and ends with a parenthesis,
    but those two do not match each other, so it is returned as it is. Text
    holding a quote is left alone, since a parenthesis inside a string or
    character literal does not nest.

    Examples
    --------
    >>> _strip_outer_parens("((self->handle->x))")
    'self->handle->x'
    >>> _strip_outer_parens("(a) || (b)")
    '(a) || (b)'
    >>> _strip_outer_parens("(a || b)")
    'a || b'
    """
    while (
        text.startswith("(")
        and text.endswith(")")
        and "'" not in text
        and '"' not in text
    ):
        depth = 0
        for i, ch in enumerate(text):
            depth += {"(": 1, ")": -1}.get(ch, 0)
            if depth == 0 and i < len(text) - 1:
                return text
        text = text[1:-1].strip()
    return text


def _c_key(expr: str) -> str:
    """The form two C expressions are compared in: `_c_squash` and
    `_strip_outer_parens`, and nothing looser."""
    return _strip_outer_parens(_c_squash(expr))


def condition_doc_name(condition: str, properties: "list[dict]") -> str:
    """What a warning's docstring calls its *condition* (gh-2534).

    A bare identifier names a state field and is shown as it is, which is
    what every docstring rendered before gh-601. An expression is C: shown
    verbatim, a Python caller reads ``self->handle->search->underpowered``
    in a docstring that has no such thing. When a property declared on the
    same class reads that exact value -- its ``expr`` equal to the condition
    after `_c_key`, so parenthesised or re-spaced but not otherwise
    rewritten -- the docstring names the property, the one name a caller
    can read it by. No new manifest key says so: the property already
    declares which Python name reads that C value. The first such property
    in the class's order wins. With none, the expression is shown as before.

    Parameters
    ----------
    condition : str
        The warning's declared ``condition``.
    properties : list of dict
        The properties of the class the warning is on, as the class binds
        them -- for a view, `_stubs.view_overlay`'s merge, so an excluded
        parent property is not a candidate and an inherited one is.

    Examples
    --------
    >>> props = [{"name": "underpowered",
    ...           "expr": "(self->handle->search->underpowered)"}]
    >>> condition_doc_name("self->handle->search->underpowered", props)
    'underpowered'
    >>> condition_doc_name("self->handle->other", props)
    'self->handle->other'
    >>> condition_doc_name("underpowered", [])
    'underpowered'
    """
    if _IDENT.match(condition):
        return condition
    key = _c_key(condition)
    for prop in properties:
        expr = prop.get("expr") or ""
        if expr and _c_key(expr) == key:
            return prop["name"]
    return condition


def warns_doc(
    warnings: "list[dict]", properties: "list[dict] | None" = None
) -> "list[tuple[str, str]]":
    """The ``warns=`` argument for a component's class docstring (gh-805 §F).

    Built from the same ``[[<obj>.warnings]]`` entries `make_warnings_ctx`
    compiles into the ``PyErr_WarnEx`` block, so a documented category is by
    construction the category the binding emits.

    The description names the state field that gates the warning as well as
    quoting the message. A caller who sees the warning wants to know what
    provoked it, and the condition is a field on the object's own state — the
    one piece of the contract that is visible in the author's C and nowhere in
    the Python signature.

    Parameters
    ----------
    warnings : list of dict
        Entries with ``condition``, ``category`` and ``message``, as
        `_config.warnings` returns them.
    properties : list of dict, optional
        The class's properties; an expression condition one of them reads is
        named by that property (`condition_doc_name`, gh-2534).

    Examples
    --------
    >>> warns_doc([])
    []
    >>> cat, desc = warns_doc([{"condition": "underpowered",
    ...                         "category": "UserWarning",
    ...                         "message": "under-powered"}])[0]
    >>> cat
    'UserWarning'
    >>> desc
    'Emitted after construction when ``underpowered`` holds: ``under-powered``.'
    """
    out: list[tuple[str, str]] = []
    for w in warnings:
        category = w.get("category", "UserWarning")
        message = w.get("message", "")
        condition = condition_doc_name(
            w.get("condition", ""), properties or []
        )
        out.append(
            (
                category,
                f"Emitted after construction when ``{condition}`` holds: "
                f"``{message}``.",
            )
        )
    return out


def make_warnings_ctx(
    component: str,
    Component: str,
    warnings: list[dict],
) -> dict[str, str]:
    """Build the post-construction ``PyErr_WarnEx`` block (gh-481).

    Parameters
    ----------
    component : str
        Lowercase component id, e.g. ``acq``.
    Component : str
        Class-cased name, e.g. ``Acquisition``. Unused today; accepted so the
        signature matches the other ``make_*_ctx`` builders.
    warnings : list of dict
        Entries with ``after`` (only ``__init__`` today), ``condition``
        (a bool field on the state struct), ``category``, ``message``, and an
        optional ``stacklevel`` (default 1 — points at the caller's
        construction site, which is what a user needs to see).

    Returns
    -------
    dict
        Single key ``init_warn_block``. Empty string when no warnings are
        declared, so a non-adopting component renders byte-identically to
        before gh-481.

    Notes
    -----
    ``PyErr_WarnEx`` returns -1 when the warning was escalated to an exception
    (``-W error``), so the generated block propagates that as an ``__init__``
    failure rather than swallowing it — under ``-W error`` the construction
    genuinely did not succeed.

    Examples
    --------
    >>> ctx = make_warnings_ctx("acq", "Acquisition", [
    ...     {"condition": "underpowered", "category": "UserWarning",
    ...      "message": "under-powered"}])
    >>> print(ctx["init_warn_block"], end="")
        if (self->handle->underpowered) {
            if (PyErr_WarnEx(PyExc_UserWarning,
                             "under-powered",
                             1) < 0)
                return -1;
        }
    >>> make_warnings_ctx("acq", "Acquisition", [])["init_warn_block"]
    ''
    """
    _EMPTY = {"init_warn_block": ""}
    if not warnings:
        return _EMPTY

    parts: list[str] = []
    for w in warnings:
        cond = w["condition"]
        category = w.get("category", "UserWarning")
        stacklevel = int(w.get("stacklevel", 1) or 1)
        msg = _c_string_literal(w["message"], 25)
        parts.append(
            f"    if ({condition_expr(cond)}) {{\n"
            f"        if (PyErr_WarnEx(PyExc_{category},\n"
            f"{msg},\n"
            f"                         {stacklevel}) < 0)\n"
            f"            return -1;\n"
            f"    }}\n"
        )
    return {"init_warn_block": "".join(parts)}


def pending_error_c(fail: str, indent: int = 8) -> str:
    """Leave a constructor that failed with the error it already has.

    A ``create()`` that waits -- for a server, for the other end of a pipe --
    returns NULL when Ctrl-C interrupts the wait. CPython only notes the
    signal; ``KeyboardInterrupt`` is raised when something asks. So every
    face that turns a NULL into an exception asks first: an error the C code
    left set, or one a pending signal raises, is the outcome, and the site's
    own exception is for a refusal with neither. Otherwise a program that
    catches that exception and tries again cannot be stopped.

    With nothing pending the two calls change nothing, so no key turns this
    on. The caller holds the GIL here.

    Parameters
    ----------
    fail : str
        The site's exit statement, ``return -1;`` in a ``tp_init`` and
        ``return NULL;`` in a factory.
    indent : int, optional
        Column of the ``if``.

    Examples
    --------
    >>> print(pending_error_c("return NULL;", indent=4), end="")
        if (PyErr_Occurred() || PyErr_CheckSignals())
            return NULL;
    """
    pad = " " * indent
    return (
        f"{pad}if (PyErr_Occurred() || PyErr_CheckSignals())\n"
        f"{pad}    {fail}\n"
    )


def make_errors_ctx(
    component: str,
    category: str = "",
    message: str = "",
    create_fn: "str | None" = None,
    handle_expr: str = "self->handle",
    undeclared_body: str = "",
    *,
    csym: str,
    why: bool = False,
    errno: "dict | None" = None,
) -> dict[str, str]:
    """Build the create()-failure translation block (gh-482).

    Parameters
    ----------
    component : str
        Lowercase component id, e.g. ``acq``.
    category : str, optional
        A name from `_config.ERROR_CATEGORIES`. Empty means undeclared, which
        yields the historical ``MemoryError`` block unchanged.
    message : str, optional
        Text for the raised exception. Ignored when `category` is empty.
    handle_expr : str, optional
        The C expression tested for NULL. Objects store their state in
        ``self->handle``; a ``kind = "handle"`` module uses ``self->h``
        (gh-514).
    undeclared_body : str, optional
        Overrides the ``category``-empty body. A handle's historical failure
        text is a one-line ``RuntimeError``, not the object's two-line
        ``MemoryError``, so it passes its own here — that keeps every existing
        handle module's generated C byte-identical while still sharing the
        *declared* rendering below, which is the part gh-514 needed.
    why : bool, optional
        The object's ``create_why`` (gh-2552): the constructor took a
        trailing ``const char **why`` and the binding passed the address of
        `WHY_LOCAL`. A refusal that wrote a sentence raises it as
        *category*; one that wrote none keeps *message*. Through
        `reason_raise_c`, the one emitter of that choice. Only read with a
        declared *category* -- `_config` refuses ``create_why`` without
        one, as gh-1706 refuses ``why`` without ``check_return``.
    errno : dict, optional
        The constructor's ``create_errno`` / ``create_filename`` in a
        method's spelling (gh-3208): `errno_raise_c` goes ahead of the raise.

    Returns
    -------
    dict
        Single key ``create_fail_block``.

    Notes
    -----
    The undeclared raise is the text this block replaced in
    ``templates/c/src/component_ext.c``, so a component that declares no
    create_error raises exactly what it did before gh-482. Every form opens
    with `pending_error_c`, so Ctrl-C during the call comes out as itself.

    Examples
    --------
    >>> print(make_errors_ctx("acq", csym="acq")["create_fail_block"], end="")
        if (!self->handle) {
            if (PyErr_Occurred() || PyErr_CheckSignals())
                return -1;
            PyErr_SetString(PyExc_MemoryError,
                            "acq_create returned NULL");
            return -1;
        }
    >>> out = make_errors_ctx("acq", "ValueError", "bad params", csym="acq")
    >>> print(out["create_fail_block"], end="")
        if (!self->handle) {
            if (PyErr_Occurred() || PyErr_CheckSignals())
                return -1;
            PyErr_SetString(PyExc_ValueError,
                            "bad params");
            return -1;
        }
    >>> out = make_errors_ctx(
    ...     "acq", "ValueError", "bad params", csym="acq", why=True
    ... )
    >>> print(out["create_fail_block"], end="")
        if (!self->handle) {
            if (PyErr_Occurred() || PyErr_CheckSignals())
                return -1;
            if (_why)
                PyErr_SetString(PyExc_ValueError, _why);
            else
                PyErr_SetString(PyExc_ValueError,
                                "bad params");
            return -1;
        }
    """
    if not category:
        # The pre-gh-482 hardcoded template text, to the byte. gh-509: when the
        # object overrides its constructor name (create_fn), the message names
        # the function that actually returned NULL — default None preserves the
        # historical ``<component>_create`` text byte-for-byte.
        _cfn = CSYM.create_name(csym, create_fn)
        body = undeclared_body or (
            "        PyErr_SetString(PyExc_MemoryError,\n"
            f'                        "{_cfn} returned NULL");\n'
        )
    else:
        # Under `why` the raise sits one block deeper (`reason_raise_c`'s
        # `else`), so the literal is wrapped for its real column, then handed
        # over relative to the raise's own, as that emitter takes it.
        _deeper = 4 if why else 0
        literal = "\n".join(
            ln[8 + _deeper :]
            for ln in _c_string_literal(message, 24 + _deeper).split("\n")
        )
        body = errno_raise_c(
            errno or {},
            WHY_LOCAL if why else "",
            fail="return -1;",
            message=message,
            filename=bool((errno or {}).get("error_filename")),
        ) + reason_raise_c(
            f"PyErr_SetString(PyExc_{category},\n{literal});\n",
            WHY_LOCAL if why else "",
            indent=8,
            category=category,
        )
    return {
        "create_fail_block": (
            f"    if (!{handle_expr}) {{\n"
            + pending_error_c("return -1;")
            + f"{body}        return -1;\n    }}\n"
        )
    }
