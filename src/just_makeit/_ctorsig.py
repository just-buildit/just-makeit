"""_ctorsig.py — the manifest's create() against the one the header declares.

gh-1076. `jm status --check` compares the manifest against the files jm
**owns**, and every one of them can be self-consistent while being wrong: the
stub, the binding and the aggregator all render from the same `init_params`,
so they agree with each other by construction. The only file that can disagree
is the sacred `_core.c` — which jm never reads — and the `_core.h` declaration
it is compiled against.

Measured on 0.63.3, and the measurement is sharper than the report. Reordering
a hand-written `create()`'s parameters:

* on a **standalone** object, `_core.h` is a manifest-owned file, so the
  whole-file diff catches it and `jm status` reports `STALE`;
* on a **module** object, the same file with the same edit reports
  ``OK — up to date``.

One file, one edit, caught in one layout and invisible in the other. doppler
carried exactly that — a manifest declaring one `float[]` param against a C
constructor taking ``(size_t num_taps, const float *h)`` — for long enough
that it was found by reviewing an unrelated jm change rather than by any gate.

Why it matters more than the one object: the manifest is what
`jm regenerate` and every future reconciliation read. While the two disagree,
regenerating writes a `create()` that does not compile. The trap stays armed
for whoever regenerates next.

What this checks, and what it deliberately does not
---------------------------------------------------
jm **injects** the `<comp>_create(...)` declaration into the sacred header, so
it already holds the rendered form. This asks it to verify what it injected
rather than only write it — one targeted comparison that does not depend on
the whole-file diff, and therefore answers the same way in both layouts.

`_core.c` is not read by that check. A definition that disagrees with its
own header in a parameter's TYPE or count will not compile, so checking the
header puts that much of the definition under the compiler's gate for free.

What the compiler cannot see is the same types in a different order: swap two
``double`` parameters in the manifest and `apply` rewrites the prototype, the
definition keeps the old order, and every caller following the header passes
them swapped (gh-2465). So :func:`order_drift` does read the author's C: the
declarations the replay renders against the definitions the author wrote,
for every function jm declares -- `create()`, a method, a module function --
and `apply` refuses, `status` reports, what it finds.

Which side is stale is not decidable here, exactly as with the gh-442
init-param default drift this sits beside — jm cannot know whether the author
meant to change the C or forgot to change the manifest. So the finding names
both and asks for one to move, and is never suppressed: an unsuppressible
finding is right when the alternative is a project that cannot be regenerated.
"""

from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from . import _config as C
from . import _csym
from . import _incpath as INC
from . import _links as LK


@dataclass(frozen=True)
class CtorDrift:
    """A `create()` the header declares differently from the manifest."""

    component: str
    rel: str  #: POSIX path of the header, relative to the project root
    declared: str  #: the parameter list as the header spells it
    rendered: str  #: the parameter list the manifest renders
    csym: str  #: the component's C symbol stem (gh-1591)
    #: the constructor compared: `create()`, its ``create_fn``, or a view's
    fn: str
    #: which C spelling *declared* is: the header's declaration, or (gh-2588)
    #: the author's definition, in a ``.c`` or an inline one in the header
    side: str = "header"
    view: str = ""  #: the view *fn* builds, ``""`` for the object's create()
    #: POSIX path of the ``_core.c`` beside the header, where jm stubbed *fn*
    stub_rel: str = ""

    def view_remedy(self) -> str:
        """What to edit when *fn* is a view's constructor (gh-3005).

        The binding calls it with what the manifest derives -- the object's
        ``--array-arg``s, its state or the init-params -- so the header and
        the stub are what to change, and the prototype is printed to paste.

        >>> d = CtorDrift("o", "inc/o_core.h", "double g",
        ...               "int n, double g", "p_o", "p_v", view="V",
        ...               stub_rel="src/o_core.c")
        >>> print(d.view_remedy())
        p_v() builds view V, whose parameters jm derives from the manifest.
        Change its declaration in inc/o_core.h to
            p_o_state_t *p_v(int n, double g);
        and give its definition in src/o_core.c
        the same parameters, dropping any `(void)name;` left
        for one it no longer takes.
        """
        return (
            f"{self.fn}() builds view {self.view}, whose parameters jm"
            " derives from the manifest.\n"
            f"Change its declaration in {self.rel} to\n"
            f"    {self.csym}_state_t *{self.fn}({self.rendered});\n"
            f"and give its definition in {self.stub_rel}\n"
            "the same parameters, dropping any `(void)name;` left\n"
            "for one it no longer takes."
        )

    def describe(self) -> str:
        """One warning, naming both sides and what to do about it."""
        if self.view:
            return (
                f"{self.rel}\n"
                f"    header:   ({self.declared})\n"
                f"    manifest: ({self.rendered})\n"
                + textwrap.indent(self.view_remedy(), "  ")
            )
        return (
            f"{self.rel}\n"
            f"  {self.fn}() takes different"
            " parameters in the"
            " header than the\n"
            "  manifest renders. jm cannot tell which side is stale.\n"
            f"    header:   ({self.declared})\n"
            f"    manifest: ({self.rendered})\n"
            "  Fix one to match. Until they agree, `jm regenerate"
            f" {self.component}` writes a\n"
            "  create() that does not compile against your _core.c."
        )


def _norm(params: str) -> str:
    """One spelling for a C parameter list, so only real differences show.

    Collapses runs of whitespace and pulls each ``*`` onto its pointee, so
    ``const float* h``, ``const float *h`` and ``const  float  *  h`` compare
    equal. **Order is not normalised** — order is the entire finding.

    Examples
    --------
    >>> _norm("const float* h,size_t  h_len")
    'const float *h, size_t h_len'
    >>> _norm("void")
    'void'
    >>> _norm("size_t h_len, const float *h") == _norm("const float *h, size_t h_len")
    False
    """
    parts = []
    for p in params.split(","):
        p = re.sub(r"\s+", " ", p).strip()
        p = re.sub(r"\s*\*\s*", " *", p)
        parts.append(p)
    return ", ".join(x for x in parts if x)


def split_params(params: str) -> list[str]:
    """The top-level items of a C parameter or argument list.

    One splitter for both sides gh-1502 compares -- the prototype's
    parameters and the ``@code`` example's arguments -- so a count of one
    cannot disagree with a count of the other by construction. Commas inside
    parentheses (a cast, a nested call) do not split, and a list that is
    ``void`` or empty has no items.

    Examples
    --------
    >>> split_params("int level, const float *h, size_t h_len")
    ['int level', 'const float *h', 'size_t h_len']
    >>> split_params("f(a, b), 0")
    ['f(a, b)', '0']
    >>> split_params("void"), split_params("  ")
    ([], [])
    """
    items: list[str] = []
    depth = 0
    cur = ""
    for ch in params:
        if ch == "," and depth == 0:
            items.append(cur.strip())
            cur = ""
            continue
        depth += {"(": 1, ")": -1}.get(ch, 0)
        cur += ch
    items.append(cur.strip())
    items = [x for x in items if x]
    return [] if items == ["void"] else items


def param_decls(params: str) -> "list[tuple[str, str]]":
    """``(type, name)`` for each parameter a C parameter list declares.

    The inverse of `_types.c_param_list`, over :func:`split_params`: the
    name is the trailing identifier and everything before it, ``*``
    included, is the type. A list that is ``void`` or empty declares
    nothing.

    Examples
    --------
    >>> param_decls("const float *h, size_t h_len, int level")
    [('const float *', 'h'), ('size_t', 'h_len'), ('int', 'level')]
    >>> param_decls("void")
    []
    """
    decls = []
    for p in split_params(params):
        m = re.fullmatch(r"(.*?[\s*])(\w+)", p)
        decls.append((m.group(1).rstrip(), m.group(2)))
    return decls


def suppress_unread(
    params: str, read: "set[str] | frozenset[str]" = frozenset()
) -> str:
    """The line a stub body needs for each parameter it does not read.

    gh-1857: a scaffolded constructor or ``reset()`` is the author's to
    write, and until they do its parameters go unread -- which
    ``-Wall -Wextra`` reports as ``-Wunused-parameter``, an error under
    ``-Werror``. Every other stub jm writes already says ``(void)name;``
    for each parameter (`_types.c_param_suppress`); this is the same
    statement for a stub whose parameter list exists only as rendered
    text, minus the names in *read*, which the generated body already
    uses. The author's body replaces the stub's, and the line with it.

    Parameters
    ----------
    params : str
        The rendered C parameter list, as the prototype carries it.
    read : set of str
        Parameters the generated body already reads (``obj->k = k;``).

    Returns
    -------
    str
        One indented line, or ``""`` when every parameter is read.

    Examples
    --------
    >>> suppress_unread("const float *h, size_t h_len, int k", {"k"})
    '    (void)h; (void)h_len;'
    >>> suppress_unread("void")
    ''
    """
    names = [n for _, n in param_decls(params) if n not in read]
    return "    " + " ".join(f"(void){n};" for n in names) if names else ""


def _header_text(root: Path, component: str) -> str | None:
    """``<comp>_core.h`` as text, or ``None`` when it cannot be read."""
    path = INC.core_h(root, component)
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def declared_params(
    root: Path, component: str, create_fn: str, home: str = ""
) -> str | None:
    """The parameter list ``<comp>_core.h`` declares for *create_fn*.

    *home* is the object whose header declares it when that is not
    *component*: a view's ``create_core`` (gh-2681). The state type the
    prototype returns is still *component*'s.

    Returns
    -------
    str or None
        ``None`` when there is nothing to compare against — the header is
        absent, unreadable, or carries no declaration of this symbol.

    ``None`` is deliberately distinct from ``""`` (a declaration taking no
    parameters, spelled ``void``). A check that cannot read its input has not
    passed, and collapsing the two is how a gate comes to report clean over a
    tree it never looked at — the shape gh-1033 was filed for one module over.
    """
    text = _header_text(root, home or component)
    if text is None:
        return None
    # The declaration jm injects, as it injects it: the state pointer return,
    # the symbol, and everything up to the closing paren. Anchored to a
    # statement start so a `create()` named inside a Doxygen block or an
    # example line is not mistaken for the declaration.
    # The SYMBOL stem (gh-1591): under c_prefix the type is `<p>_<comp>_state_t`,
    # and the bare spelling found nothing -- which reads as "no declaration",
    # so the whole gh-1076 check went blind on a prefixed project.
    m = re.search(
        rf"^\s*{re.escape(_csym.stem(root, component))}_state_t\s*\*\s*"
        rf"{re.escape(create_fn)}\s*\(([^;]*?)\)\s*;",
        text,
        re.M | re.S,
    )
    if m is None:
        return None
    return _norm(m.group(1))


def drift(root: Path, cfg: dict) -> list[CtorDrift]:
    """Every constructor whose header and manifest disagree.

    An object's `create()` -- its ``create_fn`` when it declares one -- and
    every view's ``create_fn`` (gh-2552: a view's prototype is injected into
    the same sacred header, and drifted with no finding) -- or into its
    ``create_core``'s header, which is then the one read (gh-2681).

    Silent for a component jm cannot render (a manifest shape the context
    builders reject is a different finding, already reported elsewhere) and
    for one whose header declares no `create()` at all — `no_ctor` and
    `no_state` shapes legitimately have none.

    Silent, too, for an object in a ``no_generate`` module (gh-2117): jm
    injects no declaration into its header and renders no `create()` for
    it, so there is nothing of jm's to check -- and the finding's advice,
    that `jm regenerate` would write a `create()` that does not compile,
    names a command that refuses on it (gh-2087).
    """
    from . import _glue
    from ._view import ctors_of

    pkg = C.project_name(cfg) or ""
    out: list[CtorDrift] = []
    for comp in C.components(cfg):
        if C.hand_written_module(cfg, comp) is not None:
            continue
        try:
            ctx = _glue.component_ctx(cfg, comp, pkg, root)
        except Exception:
            # A manifest jm cannot render is not this check's finding to
            # report, and raising here would replace a specific diagnostic
            # somewhere else with a traceback out of `jm status`.
            continue
        rendered = ctx.get("create_params")
        if not rendered:
            continue
        # `create_name`, not `create_fn`: the context publishes an object's
        # override under that key and never sets `create_fn` (gh-1494).
        ctors = [(_csym.ctx_create_name(ctx), rendered, comp, "")]
        for v in C.views(cfg, comp):
            try:
                ctors.append(
                    (
                        v["create_fn"],
                        ctors_of(cfg, comp, v)[0][1],
                        # gh-2681: declared where its core is.
                        C.view_create_core(cfg, comp, v),
                        v["class_name"],
                    )
                )
            except Exception:
                continue  # as above: not this check's finding
        for create_fn, params, home, view in ctors:
            declared = declared_params(root, comp, create_fn, home)
            if declared is None or declared == _norm(params):
                continue
            out.append(
                CtorDrift(
                    component=comp,
                    rel=INC.core_rel(home, cfg),
                    declared=declared,
                    rendered=_norm(params),
                    csym=_csym.stem(cfg, comp),
                    fn=create_fn,
                    view=view,
                    stub_rel=(INC.src_path(root, home, cfg) / f"{home}_core.c")
                    .relative_to(root)
                    .as_posix(),
                )
            )
    return out


#: A parameter list with at most one level of nested parentheses (a
#: function-pointer parameter), and never a ``;``, ``{`` or ``}`` -- so a
#: match cannot run from one function's name across another's body.
_PARAMS = r"([^;{}()]*(?:\([^;{}()]*\)[^;{}()]*)*)"
_SIGNATURE = re.compile(r"\b([A-Za-z_]\w*)\s*\(" + _PARAMS + r"\)\s*([;{])")

#: Qualifiers a definition may add or drop against its declaration without
#: changing which argument binds to which parameter (``JM_RESTRICT`` is
#: gh-169's decorative one).
_QUALIFIERS = re.compile(
    r"\b(?:const|volatile|restrict|__restrict__|__restrict|JM_RESTRICT)\b"
)


class Signature(NamedTuple):
    """One file-scope function :func:`signatures` found."""

    name: str
    params: str  #: the parameter list as compared: comments blanked
    kind: str  #: ``"decl"`` (a prototype) or ``"def"`` (a body follows)
    at: int  #: where the name starts in the text
    static: bool  #: declared ``static`` (``static inline`` included)
    spelled: str  #: the parameter list as written, for display


_PP_IF = re.compile(r"^\s*#\s*if(?:n?def)?\b")
_PP_IF0 = re.compile(r"^\s*#\s*if\s+0\s*$")
_PP_ELSE = re.compile(r"^\s*#\s*(?:else|elif)\b")
_PP_ENDIF = re.compile(r"^\s*#\s*endif\b")


def _live(mask: str) -> str:
    r"""*mask* with every ``#if 0`` region blanked, newlines kept.

    The one conditional read without evaluating anything: ``#if 0`` is dead
    code by construction, so a definition there is no definition (gh-2465).
    A nested ``#if`` inside it is dead with it, and the region ends at its
    own ``#endif`` -- or at an ``#else`` / ``#elif`` of its own, whose
    branch is live. Every other conditional is left alone: both arms are
    read, as they always were.

    >>> _live("a\n#if 0\nb\n#if X\nc\n#endif\nd\n#else\ne\n#endif\n")
    'a\n     \n \n     \n \n      \n \n#else\ne\n#endif\n'
    """
    out = []
    depth = 0  # 0: live; else the #if nesting inside a dead region
    for line in mask.splitlines(keepends=True):
        if depth == 0:
            if _PP_IF0.match(line):
                depth = 1
                out.append(re.sub(r"[^\n]", " ", line))
                continue
            out.append(line)
            continue
        if _PP_IF.match(line):
            depth += 1
        elif _PP_ENDIF.match(line):
            depth -= 1
            if depth == 0:
                # The region's own #endif closes the conditional; blank it
                # like the #if 0 that opened it.
                out.append(re.sub(r"[^\n]", " ", line))
                continue
        elif depth == 1 and _PP_ELSE.match(line):
            depth = 0
            out.append(line)
            continue
        out.append(re.sub(r"[^\n]", " ", line))
    return "".join(out)


def signatures(text: str) -> "list[Signature]":
    """Every file-scope function *text* declares or defines.

    Read on `_docsync._code_mask`, so a comment or string never answers --
    not even one inside a parameter list, which ``params`` has blanked
    (``spelled`` keeps it, for display) -- and kept to file scope with
    `_csym._file_scope`, so a call inside a body (``f(a, b);``), a control
    statement (``if (x) {``) and a ``#define`` are not functions. An
    ``#if 0`` region is dead code and is not read (:func:`_live`).

    Examples
    --------
    >>> sigs = signatures('''int f(int a /* dB */, int b);
    ... /* g(int x); */
    ... #if 0
    ... int g(int z, int y) { return 0; }
    ... #endif
    ... static inline int g(int y, int z) { return f(z, y); }
    ... ''')
    >>> [(x.name, x.params, x.kind, x.static) for x in sigs]
    [('f', 'int a , int b', 'decl', False), ('g', 'int y, int z', 'def', True)]
    >>> sigs[0].spelled
    'int a /* dB */, int b'
    """
    from ._docsync import _code_mask

    mask = _live(_code_mask(text))
    scope = _csym._file_scope(mask)
    out = []
    for m in _SIGNATURE.finditer(mask):
        # A name inside a body, or on a preprocessor line, is blank in the
        # file-scope view.
        if scope[m.start(1)] == " ":
            continue
        # The declaration's specifiers run back to the previous statement,
        # body or brace; read on the file-scope view, where a preprocessor
        # line is blank.
        head = mask[: m.start(1)]
        cut = max(head.rfind(c) for c in ";{}")
        static = bool(re.search(r"\bstatic\b", scope[cut + 1 : m.start(1)]))
        out.append(
            Signature(
                name=m.group(1),
                params=" ".join(mask[m.start(2) : m.end(2)].split()),
                kind="decl" if m.group(3) == ";" else "def",
                at=m.start(1),
                static=static,
                spelled=" ".join(text[m.start(2) : m.end(2)].split()),
            )
        )
    return out


def _shape(params: str) -> "tuple[list[str], list[str]] | None":
    """``(types, names)`` of a parameter list, or None when it is not one.

    Qualifiers are dropped from the types (:data:`_QUALIFIERS`): they never
    change which argument binds where, which is the only question asked.
    None for anything that is not ``type name`` items -- an unnamed
    parameter, an array, a function pointer -- so a list jm cannot read
    plainly is never a finding.

    Examples
    --------
    >>> _shape("const double *x, size_t n")
    (['double *', 'size_t'], ['x', 'n'])
    >>> _shape("int, int") is None
    True
    """
    types, names = [], []
    for p in split_params(_norm(params)):
        m = re.fullmatch(r"(.*?[\s*])(\w+)", p)
        if m is None or not m.group(1).strip():
            return None
        t = " ".join(_QUALIFIERS.sub(" ", m.group(1)).split())
        if not t:
            return None
        types.append(t)
        names.append(m.group(2))
    return types, names


def reordered(rendered: str, defined: str) -> bool:
    """Whether *defined* binds the arguments *rendered* names elsewhere.

    The silent case only (gh-2465): the same parameter count and types, so C
    compiles a call through the declaration against the definition, and a
    parameter name both lists share sitting at a different position, so
    that argument lands in another parameter. A type or count difference is
    the compiler's to report; a renamed parameter still binds positionally
    the same, and is not a reorder.

    Examples
    --------
    >>> reordered("double rate, double gain", "double gain, double rate")
    True
    >>> reordered("double rate, double gain", "double rate, double g")
    False
    >>> reordered("double a, int b", "int b, double a")
    False
    """
    r, d = _shape(rendered), _shape(defined)
    if r is None or d is None or r[0] != d[0]:
        return False
    at = {n: i for i, n in enumerate(d[1])}
    return any(n in at and at[n] != i for i, n in enumerate(r[1]))


@dataclass(frozen=True)
class OrderDrift:
    """A definition taking the manifest's parameters in another order."""

    fn: str  #: the C function
    rel: str  #: POSIX path of the defining file, relative to the root
    line: int  #: 1-based line of the definition's name
    defined: str  #: the parameter list as the definition spells it
    rendered: str  #: the parameter list jm renders from the manifest

    def describe(self) -> str:
        """The refusal and the finding: both orders and both ways out."""
        return (
            f"{self.rel}:{self.line} defines {self.fn}({self.defined}), but"
            f" the manifest declares {self.fn}({self.rendered}): the same"
            " types in another order, so C compiles every call and a caller"
            " following the header passes those arguments swapped. Reorder"
            " the definition's parameters (and every call site) to match the"
            " manifest, or restore the manifest's order (gh-2465)"
        )


def order_drift(root: Path, tree: Path, cfg: dict) -> "list[OrderDrift]":
    """Every author definition whose parameter order the manifest's render
    does not share (gh-2465).

    *tree* is a replay of *cfg* (`_apply.replay_project`'s render). Every
    prototype and inline definition in its headers is a declaration jm
    renders from the manifest -- the one `apply` writes into the sacred
    header, or the one the binding calls -- so the comparison needs no list
    of declaration kinds: `create()` from state or `init_params`, a method's
    `params`, a module function, an ``inline`` one, a seam. The other side is
    every definition in the author's C (`_csym._author_files`: a `_core.c`,
    the sacred `_core.h`, a module function's `.c`), the bodies jm never
    rewrites.

    Only :func:`reordered` pairs are reported. *root*'s own headers are not
    read for declarations: an apply on an older jm has already rewritten
    them, and the definition beside the rewrite is what still disagrees.
    """
    rendered: "dict[str, Signature]" = {}
    hdrs = INC.header_root(tree, cfg)
    for h in (
        sorted(
            LK.rglob(
                hdrs, "*.h", why=LK.check("the constructor parameter order")
            )
        )
        if hdrs.is_dir()
        else ()
    ):
        text = h.read_text(encoding="utf-8", errors="replace")
        for sig in signatures(text):
            rendered.setdefault(sig.name, sig)
    out: "list[OrderDrift]" = []
    for path in _csym._author_files(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        for sig in signatures(text):
            want = rendered.get(sig.name)
            if sig.kind != "def" or want is None:
                continue
            # A `static` definition has internal linkage: it is never the
            # definition of an extern prototype jm renders, only of one jm
            # itself renders `static` (an `inline` function's).
            if sig.static and not want.static:
                continue
            if not reordered(want.params, sig.params):
                continue
            out.append(
                OrderDrift(
                    fn=sig.name,
                    rel=path.relative_to(root).as_posix(),
                    line=text.count("\n", 0, sig.at) + 1,
                    # As written: `_norm` would pull a comment's `*` apart.
                    defined=sig.spelled,
                    rendered=want.spelled,
                )
            )
    return out


def _tail(params: str) -> "tuple[bool, bool]":
    """``(status, why)``: whether a parameter list ends in a method's
    ``int *status`` (gh-2584) and its ``const char **why`` (gh-2574), in
    the order `append_tail` places them.

    >>> _tail("s_t *state, int mode, const char ** why")
    (False, True)
    >>> _tail("s_t *state, int mode, int * status, const char **why")
    (True, True)
    >>> _tail("s_t *state, int *status")
    (True, False)
    >>> _tail("s_t *state, int mode")
    (False, False)
    """
    from ._context._diagnostics import STATUS_C_PARAM, WHY_C_PARAM

    parts = [p.strip() for p in _norm(params).split(",")]
    why = parts[-1] == _norm(WHY_C_PARAM)
    rest = parts[:-1] if why else parts
    status = bool(rest) and rest[-1] == _norm(STATUS_C_PARAM)
    return status, why


def tail_remedy(declared: str, rendered: str) -> str:
    """The edit that brings a header's method declaration to the manifest's
    trailing ``int *status`` / ``const char **why`` (gh-2584).

    Named by what actually differs, in `append_tail`'s order, rather than
    a sentence that always says ``why`` first: a missing ``status`` beside
    a ``why`` the header already has goes BEFORE it, not last.

    Examples
    --------
    >>> tail_remedy("s_t *s, const char **why",
    ...             "s_t *s, int *status, const char **why")
    'Add `int *status` before `const char **why` in'
    >>> tail_remedy("s_t *s", "s_t *s, int *status, const char **why")
    'Add `int *status, const char **why` last to'
    >>> tail_remedy("s_t *s", "s_t *s, const char **why")
    'Add `const char **why` last to'
    >>> tail_remedy("s_t *s, int *status", "s_t *s")
    'Remove `int *status` from'
    """
    from ._context._diagnostics import STATUS_C_PARAM, WHY_C_PARAM

    have, want = _tail(declared), _tail(rendered)
    names = (STATUS_C_PARAM, WHY_C_PARAM)
    add = [n for n, h, w in zip(names, have, want) if w and not h]
    drop = [n for n, h, w in zip(names, have, want) if h and not w]
    if add == [STATUS_C_PARAM] and have[1]:
        return f"Add `{STATUS_C_PARAM}` before `{WHY_C_PARAM}` in"
    if add:
        return f"Add `{', '.join(add)}` last to"
    return f"Remove `{', '.join(drop)}` from"


def why_drift(root: Path, tree: Path, cfg: dict) -> "list[CtorDrift]":
    """Every method whose trailing ``why`` -- or ``int *status`` ahead of it
    (gh-2584) -- the author's C and the manifest disagree about (gh-2574,
    gh-2407, gh-2588).

    `drift`'s check, for the parameter a method's ``why = true`` appends.
    The declaration *tree* (a replay of *cfg*) renders is the manifest's
    side; *root*'s C is compared with it, for every method of every object
    and its views. Only those parameters are the finding: the rest of a
    method's prototype is the author's to adopt, and every other
    disagreement is already a compile error naming the declaration.

    Both of *root*'s spellings are read, because each kind of object leaves
    a different one stale:

    - A module object's sacred header only GAINS declarations on `apply`
      (`_apply._declared_method_decls`), so adding ``why`` to a method that
      is already declared leaves the old prototype in place (gh-2574).
    - A standalone object's header IS refreshed to the manifest, but the
      DEFINITION is the author's and keeps the old signature, so the build
      fails on conflicting types while the header agrees (gh-2588). Read in
      the header (an inline definition) and in every ``.c`` of the
      component's source directory, as a definition may live next door
      (gh-275).

    One finding per file and function, the header's first.
    """
    out: "list[CtorDrift]" = []
    for comp in C.components(cfg):
        stem = _csym.stem(cfg, comp)
        rows = list(C.methods(cfg, comp))
        for v in C.views(cfg, comp):
            rows += C.resolved_view_methods(cfg, comp, v)
        syms = sorted({C.method_c_symbol(stem, m) for m in rows})
        if not syms:
            continue
        want: "dict[str, Signature]" = {}
        for sig in signatures(_read(INC.core_h(tree, comp, cfg))):
            want.setdefault(sig.name, sig)
        header = INC.core_h(root, comp, cfg)
        sources = [header] + LK.files(
            INC.src_path(root, comp, cfg),
            "*.c",
            why=LK.check("the constructors' failure reasons"),
        )
        for path in sources:
            found: "dict[str, Signature]" = {}
            for sig in signatures(_read(path)):
                found.setdefault(sig.name, sig)
            for sym in syms:
                w, h = want.get(sym), found.get(sym)
                if w is None or h is None:
                    continue
                if _tail(w.params) == _tail(h.params):
                    continue
                out.append(
                    CtorDrift(
                        component=comp,
                        rel=path.relative_to(root).as_posix(),
                        # As written, one space per run: `_norm` would
                        # print `const char * *why`.
                        declared=" ".join(h.spelled.split()),
                        rendered=" ".join(w.spelled.split()),
                        csym=stem,
                        fn=sym,
                        side="header" if h.kind == "decl" else "defined",
                    )
                )
    return out


def _read(path: Path) -> str:
    """*path*'s text, or ``""`` when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


@dataclass(frozen=True)
class ExampleDrift:
    """A file-comment example calling `create()` with the wrong arg count.

    gh-1502. The ``@code`` example at the top of ``<comp>_core.h`` is the
    author's text: jm writes it once, at scaffold time, and never again. The
    prototype below it is jm's, and `apply` rewrites it whenever the
    manifest's init params change. So the example is the one line in the
    file guaranteed to fall behind, and nothing compiles it to notice.

    **Advisory, never counted.** The header is sacred: the only way to clear
    a gating finding here would be for the author to retype what jm
    rendered, which is not an action jm may require of author text. The
    count is what this compares -- values and names are the author's to
    choose, and jm cannot tell a stale argument from a deliberate one.

    gh-2465 adds the one order jm can read: an example passing exactly the
    prototype's parameter names, as jm scaffolds it, in another order. That
    is a call the header's own reader copies with the arguments swapped.
    *order* is ``(passed, declared)``, the two name lists, when that is the
    finding; the counts then agree.
    """

    component: str
    rel: str  #: POSIX path of the header, relative to the project root
    line: int  #: 1-based line of the example's create() call
    call: str  #: the called symbol, as the example spells it
    passed: int  #: arguments the example passes
    declared: int  #: parameters the prototype declares
    order: "tuple[str, str] | None" = None  #: gh-2465, see above

    def describe(self) -> str:
        """One advisory line pair, naming the line and what to change."""
        if self.order is not None:
            return (
                f"{self.rel}:{self.line}\n"
                f"  the @code example calls {self.call}({self.order[0]});"
                " the prototype\n"
                f"  declares ({self.order[1]}). Advisory: the example is"
                " your text, and jm does not\n"
                "  rewrite it. Update the call to match the declaration."
            )
        return (
            f"{self.rel}:{self.line}\n"
            f"  the @code example calls {self.call}() with {self.passed}"
            f" argument(s); the prototype\n"
            f"  declares {self.declared}. Advisory: the example is your"
            " text, and jm does not\n"
            "  rewrite it. Update the call to match the declaration."
        )


def example_drift(root: Path, cfg: dict) -> list[ExampleDrift]:
    """Every header whose ``@code`` example mis-counts `create()`'s args.

    The example's call is found by what it assigns to -- the object's
    ``<comp>_state_t *`` -- inside the file comment's ``@code`` block, so it
    needs neither the manifest nor the context builders: the comparison is
    the example against the prototype in the SAME file, read by
    `declared_params`. Silent when either side is absent (no example, no
    create call, no prototype), because there is nothing to compare.
    """
    out: list[ExampleDrift] = []
    for comp in C.components(cfg):
        text = _header_text(root, comp)
        if text is None:
            continue
        head = re.match(r"\s*/\*\*.*?\*/", text, re.S)
        if head is None:
            continue
        block = re.search(r"@code\b(.*?)@endcode", head.group(0), re.S)
        if block is None:
            continue
        call = re.search(
            rf"\b{re.escape(_csym.stem(cfg, comp))}_state_t"
            r"\s*\*\s*\w+\s*=\s*(\w+)\s*\(",
            block.group(1),
        )
        if call is None:
            continue
        declared = declared_params(root, comp, call.group(1))
        if declared is None:
            continue
        # The arguments run to the paren that closes the call.
        rest = block.group(1)[call.end() :]
        depth, end = 1, None
        for i, ch in enumerate(rest):
            depth += {"(": 1, ")": -1}.get(ch, 0)
            if depth == 0:
                end = i
                break
        if end is None:
            continue
        args = split_params(rest[:end])
        passed = len(args)
        want = len(split_params(declared))
        order = None
        if passed == want:
            # gh-2465: the names jm scaffolds, in another order.
            shape = _shape(declared)
            names = shape[1] if shape is not None else args
            if args == names or sorted(args) != sorted(names):
                continue
            order = (", ".join(args), ", ".join(names))
        offset = head.start() + block.start(1) + call.start(1)
        out.append(
            ExampleDrift(
                component=comp,
                rel=INC.core_rel(comp, cfg),
                line=text.count("\n", 0, offset) + 1,
                call=call.group(1),
                passed=passed,
                declared=want,
                order=order,
            )
        )
    return out
