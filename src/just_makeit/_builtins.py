"""The method names an object's *generated* code already occupies.

gh-994. A component's Python surface is written down as ``[[<obj>.methods]]``
entries, and nothing stops one of those entries being named after something jm
emits itself. doppler declares ``reset`` that way in 28 objects. Before this
module existed jm answered that collision by emitting both — two definitions of
one C symbol into a create-only ``_core.c``, two ``PyMethodDef`` rows, two
``.pyi`` entries — so the tree it had just written did not compile.

There are exactly seven shapes of built-in, and the set is *derived* per
component rather than listed as reserved words, because six of the seven are
conditional: ``--no-step`` removes ``step``/``steps``, ``--no-reset``
removes ``reset``, and ``get_``/``set_`` exist only for the scalar state
fields the object actually declares. A hardcoded list would call ``step`` a
collision on an object that has no ``step``, and would miss ``get_gain``
entirely. ``--no-state`` removes nothing: a stateless object's binding still
emits ``reset()`` over ``<stem>_reset`` (gh-2529).

The consumers ask three different questions of the same derivation, and the
distinctions between them are all load-bearing:

- :func:`builtin_method_names` — *is there a C symbol behind this name?*
  ``_method.already_provides`` asks it before concluding that a definition it
  found in the tree is the built-in's rather than a method stub.
- :func:`absorbable_members` — *is there a Python member behind it?* Not the
  same set. ``<comp>_destroy`` is always a symbol, but ``destroy()`` is only a
  member while the teardown binding still answers to that name.
- :func:`reserved_python_members` — *is the name taken by something a method
  entry cannot be describing?* (gh-996.) ``create``, the context-manager
  protocol, the stream generator, the serializable triplet, a renamed
  teardown, a declared property. Those are refused rather than absorbed: jm
  accepted them and bound something other than what was asked for, which is
  the same silence, one layer up.
"""

from __future__ import annotations

import re

from . import _textio
from ._keys import truthy
from . import _incpath as INC

from . import _outbuf
from ._types import _CTYPE_META
from . import _links as LK

__all__ = [
    "absorbable_members",
    "builtin_method_names",
    "builtin_member_docs",
    "builtin_owned_members",
    "class_builtin_members",
    "member_name_errors",
    "is_builtin_symbol",
    "overridden_builtin_slots",
    "param_name_clash",
    "require_param_names",
    "require_scope_names",
    "reserved_python_members",
    "result_local",
    "unowned_slots",
]

#: For each built-in that a declared method can genuinely *replace*, the
#: render slots that carry it — the ``_core.c`` body first, then the header
#: declaration, then the Python glue.
#:
#: Only ``reset`` and ``steps`` are here, and the omissions are the point.
#: ``create`` is the constructor ``tp_init`` calls, ``destroy`` is what
#: ``tp_dealloc`` calls, ``step`` is the ``static inline`` the built-in
#: ``steps`` loop calls, and the ``get_``/``set_`` accessors back the getset
#: descriptors — jm's own generated C calls each of those with a fixed
#: signature, so there is no coherent reading of "the method replaced it".
#: Those collisions resolve the other way instead: the built-in keeps the
#: symbol and ``_method.already_provides`` skips the method's stub.
#:
#: ``builtin_reset_*`` is gh-131's original set, which suppressed the glue and
#: the header and left the ``_core.c`` body behind — the fifth slot, and the
#: whole of gh-994.
_OVERRIDE_SLOTS: "dict[str, tuple[str, ...]]" = {
    "reset": (
        "reset_c_open",
        "reset_assignments",
        "reset_c_close",
        "builtin_reset_decl",
        "builtin_reset_c",
        "builtin_reset_pmd",
        "builtin_reset_pyi",
    ),
    "steps": (
        "steps_c_impl",
        "steps_c_decl",
        "steps_ext_fn",
        "steps_def_entry",
        "pyi_steps_method",
    ),
}

#: The ctx slot holding each overridable built-in's own C declaration. Read
#: to decide whether a declared method *replaces* the built-in or merely
#: *names* it — see :func:`overridden_builtin_slots`.
_DECL_SLOT = {"reset": "builtin_reset_decl", "steps": "steps_c_decl"}


def builtin_method_names(
    state_vars: "list[tuple[str, str, str]]",
    *,
    no_step: bool = False,
    no_reset: bool = False,
) -> "frozenset[str]":
    """Bare member names an object's generated code already provides.

    Parameters
    ----------
    state_vars
        ``(name, ctype, default)`` triples, exactly as
        :func:`just_makeit._config.state_vars` returns them. Only the scalar
        ones grow accessors — an array field is exposed as a memoryview, not
        as ``get_``/``set_`` — which mirrors ``make_state_ctx``'s own
        ``scalar_vars`` filter.
    no_step, no_reset
        The object's suppression flags. Each removes the members its own
        generator would otherwise emit. ``no_state`` is deliberately not
        one: the binding emits ``reset()`` under it too, and only
        ``no_reset`` removes it (gh-542). Reading ``no_state`` here made a
        stateless object's ``reset`` no member, so a view's doc override of
        it was taken for a NEW method (gh-2529).

    Returns
    -------
    frozenset of str
        Bare names, not C symbols: ``{"create", "destroy", "reset", "step",
        "steps", "get_gain", "set_gain"}``. The caller prefixes the component
        when it wants the C symbol, so a method whose ``fn`` overrides the
        symbol is compared against the right thing.

    Examples
    --------
    >>> sorted(builtin_method_names([("gain", "double", "1.0")]))
    ['create', 'destroy', 'get_gain', 'reset', 'set_gain', 'step', 'steps']
    >>> sorted(builtin_method_names([], no_step=True, no_reset=True))
    ['create', 'destroy']

    An array field is state, but not an accessor pair:

    >>> sorted(builtin_method_names([("taps", "float[8]", "0.0f")],
    ...                             no_step=True, no_reset=True))
    ['create', 'destroy']
    """
    names = {"create", "destroy"}
    if not no_reset:
        names.add("reset")
    if not no_step:
        names |= {"step", "steps"}
    for name, ctype, _ in state_vars:
        if ctype in _CTYPE_META:
            names |= {f"get_{name}", f"set_{name}"}
    return frozenset(names)


def is_builtin_symbol(component: str, c_fn: str, builtins: "frozenset[str]"):
    """Whether *c_fn* is the C symbol of one of *builtins*.

    The inverse of the ``<component>_<member>`` naming convention every
    generator here follows, and the reason it is a function rather than an
    ``in`` test at the call site: a method that overrides its C symbol with
    ``fn`` is *not* a collision even when its Python name is ``reset``, and
    that only falls out if the comparison happens on the symbol.

    Examples
    --------
    >>> b = builtin_method_names([("gain", "double", "1.0")])
    >>> is_builtin_symbol("osc", "osc_reset", b)
    True
    >>> is_builtin_symbol("osc", "osc_get_gain", b)
    True
    >>> is_builtin_symbol("osc", "osc_tune", b)
    False

    An `fn` override moves the symbol out of the component's namespace
    entirely, so it cannot collide:

    >>> is_builtin_symbol("osc", "legacy_reset", b)
    False
    """
    prefix = f"{component}_"
    if not c_fn.startswith(prefix):
        return False
    return c_fn[len(prefix) :] in builtins


def _c_test_slots() -> "tuple[str, ...]":
    """Every slot of the C smoke test template, read off the template.

    Registration-free: a slot added to ``component_test.c`` tomorrow is
    asked the same question as the four there today.

    >>> "reset_test_c" in _c_test_slots()
    True
    """
    from . import _render as R

    return tuple(
        dict.fromkeys(re.findall(r"/\*<<(\w+)>>\*/", R.COMPONENT_TEST_C))
    )


def builtin_test_calls(name: str, ctx: dict) -> "list[str]":
    """The C smoke test's slots that call built-in *name* (gh-1937).

    A declared method that replaces a built-in (`overridden_builtin_slots`)
    gives its symbol a different signature, so a scaffolded call at the
    built-in's arity no longer compiles: ``test_<obj>_core.c`` called
    ``<obj>_reset(obj)`` after ``reset(start)`` took the symbol. A slot
    whose rendered text calls the symbol calls nothing instead -- the
    declared method's own stub is the author's to exercise. Read off the
    render, for every built-in `_OVERRIDE_SLOTS` lets a method replace.
    """
    sym = re.escape(f"{ctx.get('csym', '')}_{name}")
    return [
        s
        for s in _c_test_slots()
        if re.search(rf"\b{sym}\s*\(", ctx.get(s) or "")
    ]


def overridden_builtin_slots(
    component: str, declared_methods: "list[dict] | None", ctx: dict
) -> "list[str]":
    """Render slots to blank because a declared method *replaces* a built-in.

    Called once, while an object is being scaffolded, on the only path that
    knows the object's methods before its create-only ``_core.c`` is written:
    ``jm apply`` replaying a manifest. On the incremental path (``jm object``
    then ``jm method``) the built-in body is already on disk in a file jm must
    not rewrite, and the collision resolves the other way — see
    :func:`just_makeit._method.already_provides`.

    Naming a built-in is not the same as replacing it. doppler declares
    ``reset`` in 28 objects purely so the member appears in the manifest's
    description of the Python surface; the entry adds no parameters and no
    output shape, so the prototype it implies is *byte-identical* to the
    built-in's and the built-in's body — which actually restores the declared
    defaults — is the better scaffold. A ``reset(start)``, or a ``steps``
    turned into a variable-output method, implies a different prototype and
    genuinely does replace it.

    That question is settled by comparing prototypes rather than by a rule of
    thumb about params, because the built-in declaration in *ctx* is the very
    text being replaced: there is nothing for the comparison to drift from.

    Returns
    -------
    list of str
        Slot names to set to ``""``. Empty for every project that declares no
        colliding method, which is nearly all of them.
    """
    from ._init import _normalize_decl
    from ._method import _build_method_prototype

    out: list[str] = []
    for m in declared_methods or []:
        slots = _OVERRIDE_SLOTS.get(m.get("name", ""))
        if slots is None or m.get("fn"):
            # An `fn` override moves the symbol elsewhere: no collision, and
            # nothing to suppress.
            continue
        proto = _build_method_prototype(
            component,
            m["name"],
            m.get("arg_type", "void"),
            m.get("return_type", "void"),
            truthy(m.get("variable_output")),
            m.get("multi_output") or [],
            list(m.get("params") or []),
            m.get("out_type"),
            pass_capacity=truthy(m.get("pass_capacity")),
            batch=truthy(m.get("batch")),
            result_fields=m.get("result_fields") or [],
            single=truthy(m.get("single")),
            record_dtype=m.get("record_dtype", ""),
            borrow=truthy(m.get("borrow")),
            csym=ctx["csym"],
            max_out_fn=m.get("max_out_fn", ""),  # gh-2680
            why=truthy(m.get("why")),  # gh-2574
            status_out=truthy(m.get("status_out")),  # gh-2584
        )
        builtin = ctx.get(_DECL_SLOT[m["name"]], "")
        # The built-in's slot may carry a Doxygen block above the declaration;
        # only the declaration itself is being compared.
        builtin = builtin.strip().splitlines()[-1] if builtin.strip() else ""
        if _normalize_decl(proto) == _normalize_decl(builtin):
            continue
        out.extend(slots)
        # gh-1937: and the C smoke test's calls of it, at the built-in's
        # arity, which the replacing signature no longer accepts.
        out.extend(builtin_test_calls(m["name"], ctx))
    return out


#: For each overridable built-in, the ctx slots whose rendered text *is* its
#: body in ``_core.c``, in file order. Concatenated, they are the exact
#: substring :func:`withdraw_overridden_builtin` looks for.
_BODY_SLOTS = {
    "reset": ("reset_c_open", "reset_assignments", "reset_c_close"),
    "steps": ("steps_c_impl",),
}


def _derived_symbol(cfg: dict, component: str, method: dict) -> str:
    """The C symbol *method* of *component* binds: `C.method_c_symbol`
    over the component's stem (gh-1591). A local import, as this module's
    other readers of `_config` do."""
    from . import _config as C
    from . import _csym as CSYM

    return C.method_c_symbol(CSYM.stem(cfg, component), method)


def withdraw_overridden_builtin(
    root, cfg, pkg: str, component: str, method: dict
) -> "tuple[bool, str]":
    """Retract a built-in's body so a declared method can take its symbol.

    gh-994, the incremental half. Scaffolding from a manifest, jm knows about
    the method before it writes ``_core.c`` and simply does not emit the
    built-in (:func:`overridden_builtin_slots`). Running ``jm method`` against
    an object that already exists, the built-in's body is already in a
    create-only file — and jm is nevertheless about to *replace its
    declaration* in the sacred header, because a `steps` turned into a
    variable-output method is doppler's universal idiom (``Despreader.steps(x)``)
    and the manifest is authoritative about the signature. Leaving the body
    behind under a declaration that no longer describes it is not a
    conservative choice; it is the duplicate-symbol bug this issue is about,
    one file over.

    So the body is withdrawn — but only while it is still jm's own untouched
    scaffold, compared against the very text a fresh render produces. Once the
    author has written a real implementation there, the comparison fails and
    this returns a warning instead: jm keeps the built-in, skips the method's
    stub, and says which two lines the author must reconcile. Nothing
    hand-written is ever deleted.

    Returns
    -------
    (withdrawn, warning)
        ``(True, "")`` — the body is gone and the method now owns the symbol.
        ``(False, "")`` — the method merely *names* the built-in (identical
        prototype); there is nothing to withdraw and nothing wrong.
        ``(False, msg)`` — an override jm could not make room for.
    """
    from . import _glue
    from . import _regenerate

    name = method.get("name", "")
    slots = _BODY_SLOTS.get(name)
    if slots is None or method.get("fn"):
        return False, ""
    ctx = _glue.component_ctx(cfg, component, pkg, root)
    if not overridden_builtin_slots(component, [method], ctx):
        return False, ""  # names the built-in rather than replacing it

    core_c = INC.src_path(root, component, cfg) / f"{component}_core.c"
    if not LK.is_file(
        core_c,
        LK.absent(
            "whether a path withdraw_overridden_builtin writes or reads is there"
        ),
    ):
        return False, ""
    text = core_c.read_text(encoding="utf-8")
    body = "".join(ctx.get(s, "") for s in slots)
    found = _scaffold_body(text, body)
    if not found:
        return False, (
            f"{core_c.relative_to(root)} still defines "
            f"{_derived_symbol(cfg, component, method)}(),"
            f" and its body is no longer jm's scaffold — so it was left"
            f" alone.\n"
            f"  The declared method '{name}' has a different signature, and"
            f" jm has skipped its stub rather than write a second definition."
            f"\n  Move the body into the new signature by hand."
            f" {_regenerate.rebuild_route(cfg, component)}"
        )
    _textio.write_text(core_c, text.replace(found, "", 1))
    print(f"  update  {core_c}  (withdrew the built-in {name}())")
    return True, _refresh_c_test(root, cfg, component, name, ctx)


#: A line that only silences an unused-parameter warning: ``(void)state;``.
#: jm adds them to scaffolds over time (gh-1857), so they say nothing about
#: whether a body is still jm's.
_SUPPRESSION_RE = re.compile(r"^[ \t]*\(void\)\w+;[ \t]*\n", re.M)


def _scaffold_body(text: str, body: str) -> str:
    r"""The text in *text* that is built-in *body* as some jm rendered it,
    or ``""`` (gh-1937).

    *body* is today's render. A ``_core.c`` scaffolded by an earlier jm
    holds the same body with or without the ``(void)<param>;`` lines later
    releases added (gh-1857's ``(void)state;``), so the comparison sets
    those lines aside: the function of the same name in *text* is returned
    when it equals *body* but for them and its surrounding whitespace. Anything else in it is the
    author's, and nothing is returned.

    >>> new = "void\nf(int *s)\n{\n    /* TODO */\n    (void)s;\n}\n"
    >>> old = "void\nf(int *s)\n{\n    /* TODO */\n}\n"
    >>> print(_scaffold_body("x;\n" + old, new))
    void
    f(int *s)
    {
        /* TODO */
    }
    >>> _scaffold_body("void\nf(int *s)\n{\n    s[0] = 1;\n}\n", new)
    ''
    """
    if not body:
        return ""
    if text.count(body) == 1:
        return body
    from ._object import _extract_c_function_bodies

    want = _SUPPRESSION_RE.sub("", body).strip()
    for fn in _extract_c_function_bodies(body, require_static=False):
        have = _extract_c_function_bodies(text, require_static=False).get(fn)
        if (
            have
            and text.count(have) == 1
            and _SUPPRESSION_RE.sub("", have).strip() == want
        ):
            return have
        return ""
    return ""


def _refresh_c_test(root, cfg, component: str, name: str, ctx: dict) -> str:
    """Take the withdrawn built-in's calls out of the C smoke test.

    ``test_<obj>_core.c`` is the author's once they grow it (`_createonly`),
    so it is rewritten only while it is still exactly jm's scaffold -- the
    render of *ctx*, the object as it stood -- and then to the same render
    with the built-in's calls blanked (`builtin_test_calls`). An author's
    test that still calls it gets a warning naming the call, since it no
    longer compiles against the declared signature. Returns that warning,
    or ``""``.
    """
    from . import _render as R

    calls = builtin_test_calls(name, ctx)
    path = INC.native_path(root, "test", component, cfg)
    if not calls or not LK.is_file(
        path,
        LK.absent("whether a path _refresh_c_test writes or reads is there"),
    ):
        return ""
    text = path.read_text(encoding="utf-8")
    from . import _config as C

    if text == R.render_component_test_c(ctx):
        # gh-2116 / gh-2906: the one write guard -- a `no_generate` module,
        # or a file `status_allow` names, keeps it.
        if not C.may_write_module_file(
            cfg, C.component_module(cfg, component), root, path
        ):
            from ._object import kept

            kept(path)
            return ""
        _textio.write_text(
            path,
            R.render_component_test_c({**ctx, **dict.fromkeys(calls, "")}),
        )
        print(f"  update  {path}  (dropped its call of the built-in {name}())")
        return ""
    sym = f"{ctx.get('csym', '')}_{name}"
    if re.search(rf"\b{re.escape(sym)}\s*\(", text):
        return (
            f"{path.relative_to(root)} calls {sym}() with the built-in's"
            f" arguments, and the declared method '{name}' has a different"
            " signature: update the call, or the C test will not compile."
        )
    return ""


def absorbable_members(cfg, component: str) -> "frozenset[str]":
    """The built-in names a declared method entry may legitimately claim.

    gh-994's six, but stated as Python **members** rather than as C symbols,
    and the difference is not academic. ``<comp>_destroy`` is always a C
    symbol; ``destroy()`` is only a member while the teardown binding still
    answers to that name. Rename it with ``[<obj>.destroy] name = "close"``
    and an entry called ``destroy`` collides with nothing — it is an ordinary
    method — while ``close`` becomes the reserved one.

    Conflating the two bound nothing at all: the entry was treated as
    describing a built-in that no longer existed, so its glue was suppressed
    and no ``PyMethodDef`` row took its place. The same silent-nothing
    ``create`` produces, reached from the other side.

    ``create`` is absent for that reason: it is a C symbol with no member.
    """
    from . import _config as C
    from ._context._destroy import destroy_py_names

    names = set(
        builtin_method_names(
            C.state_vars(cfg, component),
            no_step=C.is_no_step(cfg, component),
            no_reset=C.is_no_reset(cfg, component),
        )
    )
    names.discard("create")
    if "destroy" not in destroy_py_names(C.destroy_spec(cfg, component)):
        names.discard("destroy")
    return frozenset(names)


def builtin_owned_members(
    root,
    cfg,
    component: str,
    ctx: dict,
    methods: "list[dict] | None" = None,
) -> "frozenset[str]":
    """Declared methods whose C symbol a built-in kept (gh-994).

    The glue counterpart of :func:`overridden_builtin_slots`, and the reason
    it reads the tree rather than the manifest: which of the two owns the
    symbol is a fact about what was *written*, and the two paths settle it
    differently. Scaffolding from a manifest, the built-in is suppressed
    before ``_core.c`` is written and the method owns it. Adding a method to
    an existing object, ``_core.c`` is create-only and already holds the
    built-in's body, so the built-in keeps it and the method's stub is
    skipped — at which point the method must not bind a second Python member
    either, or ``_ext.c`` carries two definitions of one wrapper.

    Returns the bare member names, ready for ``make_methods_ctx``'s
    ``builtin_members``. Empty — the overwhelmingly common case — costs one
    manifest lookup and no file read.
    """
    from . import _config as C
    from ._method import already_provides

    # A view passes its own surface (gh-1951): it may name a built-in its
    # parent does not.
    declared = C.methods(cfg, component) if methods is None else methods
    if not declared:
        return frozenset()
    builtins = builtin_method_names(
        C.state_vars(cfg, component),
        no_step=C.is_no_step(cfg, component),
        no_reset=C.is_no_reset(cfg, component),
    )
    # Members, not symbols: a built-in that owns `<comp>_destroy` but binds
    # it under another Python name provides no `destroy()` for the entry to
    # describe, so suppressing the entry's glue there would leave the member
    # unbound entirely.
    members = absorbable_members(cfg, component)
    owned = set()
    for m in declared:
        name = m.get("name", "")
        if name not in builtins or name not in members:
            continue
        c_fn = _derived_symbol(cfg, component, m)
        if name in _DECL_SLOT:
            # gh-1951: `reset` and `steps` are the two a method replaces,
            # glue and all (`_OVERRIDE_SLOTS`; `reset` by its name alone).
            # Its own wrapper, and its `doc`, is then the member. The
            # built-in keeps them only while the tree still defines it
            # beside a method that differs -- one jm could not withdraw.
            if overridden_builtin_slots(component, [m], ctx):
                if _tree_keeps_builtin(root, component, c_fn, name, ctx):
                    owned.add(name)
        elif already_provides(root, component, c_fn, builtins):
            owned.add(name)
    return frozenset(owned)


def builtin_member_docs(cfg, component: str, blocks: dict) -> dict:
    """*blocks* with each manifest ``doc`` that only a built-in can carry.

    gh-1951. A method naming ``step`` or a ``get_``/``set_`` accessor adds
    no member (`builtin_owned_members`), so its ``doc`` was read by nothing.
    It becomes the summary of the block the built-in's faces already read,
    keyed at its C name, as a manifest ``doc`` is on any method (gh-1493).
    ``reset`` and ``steps`` are left out: their method's own wrapper is the
    member. ``destroy``'s docs are jm's glue (`_context._destroy`).

    Examples
    --------
    >>> cfg = {"project": {"name": "p"}, "o": {
    ...     "methods": [{"name": "step", "doc": "One tick."}]}}
    >>> builtin_member_docs(cfg, "o", {})["o_step"].brief
    'One tick.'
    """
    from . import _config as C
    from ._docstring import dc_replace, verbatim_block

    declared = [m for m in C.methods(cfg, component) if m.get("doc")]
    if not declared:
        return blocks
    carried = (
        absorbable_members(cfg, component) - set(_DECL_SLOT) - {"destroy"}
    )
    out = dict(blocks)
    for m in declared:
        if m["name"] not in carried or m.get("fn"):
            continue
        key = _derived_symbol(cfg, component, m)
        doc = str(m["doc"])
        out[key] = (
            dc_replace(out[key], brief=doc)
            if key in out
            else verbatim_block(doc)
        )
    return out


def unowned_slots(slots: "list[str]", owned: "frozenset[str]") -> list:
    """*slots* (`overridden_builtin_slots`) less those of a built-in that
    kept its member (`builtin_owned_members`): its glue stays, since no
    method wrapper takes its place (gh-1951: the class lost the member).

    Examples
    --------
    >>> unowned_slots(["builtin_reset_pmd"], frozenset({"reset"}))
    []
    """
    kept = {s for name in owned for s in _OVERRIDE_SLOTS.get(name, ())}
    return [s for s in slots if s not in kept]


def _tree_keeps_builtin(
    root, component: str, c_fn: str, name: str, ctx: dict
) -> bool:
    """Whether *component*'s C still DEFINES *c_fn* with the return type and
    parameters of the built-in *name*, as *ctx* renders it.

    The definition, in ``_core.c`` or inline in ``_core.h``: a verb renders
    the binding before it rewrites the header's prototype, but withdraws or
    appends the body first. An author's body for the method that replaced
    the built-in has the method's signature, so it does not answer.
    """
    from ._ctorsig import _norm, signatures
    from ._init import _blank_comments, _decl_start

    def shapes(text: str, kind: str) -> "set[tuple[str, str]]":
        out = set()
        for s in signatures(text):
            if s.name != c_fn or s.kind != kind:
                continue
            head = text[: s.at]
            ret = _blank_comments(head)[_decl_start(head)[1] :]
            out.add((" ".join(ret.split()), _norm(s.params)))
        return out

    slot = ctx.get(_DECL_SLOT[name], "")
    want = shapes(slot, "decl")
    core_c = INC.src_path(root, component) / f"{component}_core.c"
    return any(
        want & shapes(path.read_text(encoding="utf-8"), "def")
        for path in (core_c, INC.core_h(root, component))
        if LK.is_file(
            path,
            LK.check("whether a path _tree_keeps_builtin asks about is there"),
        )
    )


def class_builtin_members(cfg, component: str) -> "frozenset[str]":
    """The built-ins *component*'s generated class really has.

    `absorbable_members`, less the ``step`` a blockwise object (``T[]`` in
    and out) does not render.

    Examples
    --------
    >>> cfg = {"o": {"arg_type": "float[]", "return_type": "float[]"}}
    >>> sorted(class_builtin_members(cfg, "o"))
    ['destroy', 'reset', 'steps']
    """
    from . import _config as C

    members = absorbable_members(cfg, component)
    if C.arg_type(cfg, component).endswith("[]") and C.return_type(
        cfg, component
    ).endswith("[]"):
        members = members - {"step"}
    return members


def member_name_errors(
    cfg,
    component: str,
    *,
    add_method: "tuple[dict, str | None] | None" = None,
    add_property: "tuple[dict, str | None] | None" = None,
) -> "list[str]":
    """Each member of *component*'s classes that would be declared twice.

    gh-1951. A class has one namespace. These entries put a second member
    under a name one already holds, which ``jm method`` / ``property``
    reported as a ``ValueError`` traceback from the stub writer, or, when
    the two happened to be adjacent, not at all:

    - a method with its own ``fn`` named after a built-in the class keeps
      (every one but ``reset``, whose wrapper that method replaces);
    - a view's method named after something `reserved_python_members`
      lists, which an object's is already refused for;
    - a property named after a built-in, a reserved member or a method.

    A method naming a built-in with no ``fn`` describes it (gh-994) and is
    not an error. *add_method* / *add_property* is the ``(entry, view class
    or None)`` a verb is about to write, as `_csym.member_clashes` takes.

    Examples
    --------
    >>> cfg = {"project": {"name": "p"},
    ...        "o": {"properties": [{"name": "reset"}]}}
    >>> print(member_name_errors(cfg, "o")[0])
    o: property 'reset' is already a built-in method. Rename it.
    >>> member_name_errors({"project": {"name": "p"}, "o": {}}, "o",
    ...                    add_method=({"name": "destroy"}, None))
    []
    """
    from . import _config as C
    from . import _csym as CSYM

    stem = CSYM.stem(cfg, component)
    builtins = class_builtin_members(cfg, component)
    reserved = {
        name: holder
        for name, (holder, _) in reserved_python_members(
            cfg, component
        ).items()
        if holder != "a declared property"
    }
    parents = C.methods(cfg, component)
    surfaces: "list[tuple[str | None, list, list, list, list]]" = [
        (None, parents, C.properties(cfg, component), [], [])
    ]
    for v in C.views(cfg, component):
        own = C.resolved_view_methods(cfg, component, v)
        props = C.view_properties(v)
        gone_m = C.view_exclude_methods(v) | {m.get("name") for m in own}
        gone_p = C.view_exclude_properties(v) | {p.get("name") for p in props}
        surfaces.append(
            (
                v.get("class_name"),
                own,
                props,
                [m for m in parents if m.get("name") not in gone_m],
                [
                    p
                    for p in C.properties(cfg, component)
                    if p.get("name") not in gone_p
                ],
            )
        )
    out: "list[str]" = []
    for view, methods, props, inherited_m, inherited_p in surfaces:
        where = component if view is None else f"{component}'s view {view}"
        new_m = [add_method[0]] if add_method and add_method[1] == view else []
        new_p = (
            [add_property[0]]
            if add_property and add_property[1] == view
            else []
        )
        methods = [*methods, *new_m]
        props = [*props, *new_p]
        prop_names = {p.get("name") for p in [*props, *inherited_p]}
        method_names = {m.get("name") for m in [*methods, *inherited_m]}
        for m in methods:
            name, fn = m.get("name"), m.get("fn")
            # A view's override of a method its parent declares replaces
            # that member, built-in or not.
            if view is not None and name in {p.get("name") for p in parents}:
                continue
            if fn and fn != f"{stem}_{name}" and name in builtins - {"reset"}:
                out.append(
                    f"{where}: method '{name}' names its own C function"
                    f" '{fn}', but the class keeps its built-in {name}(), so"
                    " it would have two. Drop fn or rename the method."
                )
            elif view is not None and name in reserved:
                out.append(
                    f"{where}: method '{name}' is already provided by"
                    f" {reserved[name]}. Rename it."
                )
            elif view is not None and name in prop_names:
                out.append(
                    f"{where}: method '{name}' is already a property."
                    " Rename one of them."
                )
        for p in props:
            name = p.get("name")
            if name in builtins:
                holder = "a built-in method"
            elif name in reserved and name != "create":
                holder = reserved[name]
            elif name in method_names:
                holder = "a method"
            else:
                continue
            out.append(
                f"{where}: property '{name}' is already {holder}. Rename it."
            )
    return out


def reserved_python_members(cfg, component: str) -> "dict[str, str]":
    """Names on the generated class a method entry can only *collide* with.

    gh-996, the other half of gh-994. That issue settled the collisions where
    a declared method and a built-in are plausibly the *same* member — the
    entry describes what jm already emits (doppler's ``reset``), or replaces
    it outright (a ``reset(start)``). This is the set where no such reading
    exists, and where jm therefore has nothing to do but say so.

    Measured on 0.60.2, one method entry per name, on a fresh object:

    ===================  ==========================================
    ``create``           accepted; **0** PyMethodDef rows, **0**
                         ``.pyi`` entries. There is no ``create()``
                         member to absorb into — the constructor's
                         Python face is ``__init__`` — so the entry
                         bound nothing at all.
    ``__enter__``        accepted; **2** rows. The second shadows
                         jm's, so ``with obj:`` silently stopped
                         returning the object.
    ``__exit__``         accepted; **2** rows. Same shape: the
                         context manager stopped tearing down.
    ``stream``           accepted; **2** rows on a ``--streamable``
                         object, shadowing gh-201's generator.
    ``state_bytes``      accepted; **2** rows and ``_ext.c` did not
    ``get_state``        compile — ``redefinition of
    ``set_state``        Obj_state_bytes`` and friends (gh-400).
    a renamed teardown   accepted; **2** rows, so the binding
                         ``[<obj>.destroy] name``/``aliases``
                         reached was whichever came second.
    a declared property  accepted; **3** ``.pyi`` entries for one
                         name, the descriptor and the method.
    ===================  ==========================================

    Every one is a mistake with no other reading, so every one is refused
    rather than absorbed: silently binding something other than what the
    manifest asked for is the failure mode this whole issue is about.

    The six names gh-994 *does* absorb are deliberately absent — ``reset``,
    ``destroy``, ``step``, ``steps`` and the ``get_``/``set_`` accessors are a
    supported pattern, and doppler writes ``reset`` that way in 28 objects.
    Note the interaction with a renamed teardown: ``[<obj>.destroy] name =
    "close"`` moves the member, so ``close`` becomes reserved and ``destroy``
    stops being a member at all.

    Returns
    -------
    dict
        ``{member name: (what holds it, a sentence of advice)}``, ready
        to drop into an error message. Derived per component, never a word list:
        five of the eight sources are conditional.

        The remedy is carried per source because there is no general one.
        ``--fn`` is the obvious-looking answer and it is **wrong**: it renames
        the C symbol, while every collision here is on the *Python* name, so
        the generated ``PyMethodDef`` table still ends up with two rows under
        one key. Measured, after this message first said otherwise.
    """
    from . import _config as C
    from ._context._destroy import destroy_py_names

    taken: dict[str, tuple[str, str]] = {
        # `tp_init` calls `<comp>_create`; the Python face of it is __init__.
        "create": (
            "the constructor",
            "Its Python face is __init__, and `jm view` is how an object"
            " gets a second one.",
        ),
        "__enter__": (
            "the context-manager protocol",
            "jm implements __enter__/__exit__ itself.",
        ),
    }
    taken["__exit__"] = taken["__enter__"]
    for name in destroy_py_names(C.destroy_spec(cfg, component)):
        taken[name] = (
            "the teardown binding",
            f"Or move it, with [{component}.destroy] name/aliases.",
        )
    if C.is_streamable(cfg, component):
        _stream = (
            "the stream generator",
            "Or drop --streamable and write the generator yourself.",
        )
        taken["stream"] = _stream
        taken["__iter__"] = _stream
        if C.is_async_stream(cfg, component):
            taken["__aiter__"] = _stream
    if C.is_serializable(cfg, component):
        for name in ("state_bytes", "get_state", "set_state"):
            taken[name] = (
                "the serializable state-blob binding",
                "Or drop --serializable and write the binding yourself.",
            )
    for prop in C.properties(cfg, component):
        taken[prop["name"]] = (
            "a declared property",
            "Or rename the property.",
        )
    # gh-1092. gh-1079 gave a sizeable `variable_output` method an `out=`
    # buffer and, with it, the `<m>_max_out()` a caller sizes that buffer
    # WITH — a member jm now emits under a name derived from another entry's.
    # Nothing had told this derivation, so a method entry claiming that name
    # produced two `.pyi` definitions of it (and, through the splice, deleted
    # whatever was written between them).
    #
    # Conditional on `_outbuf.enabled`, like five of the sources above, and
    # for the same reason a hardcoded list would be wrong in both directions:
    # a shape it excludes (multi_output) generates no bound at all, so a
    # hand-written `<m>_max_out` entry there is correct and must keep
    # working. Reserving every `*_max_out` name would refuse exactly those.
    # gh-1998 widened `enabled` to an array beside other params, so
    # doppler's hand-written `Farrow.delay_max_out` /
    # `Resampler.execute_ctrl_max_out` entries are now jm's to emit, and are
    # refused here with the instruction to drop them; gh-2028 widened it to
    # params beside an `arg_type` input, the same way.
    for m in C.methods(cfg, component):
        if not _outbuf.has_max_out(m):
            continue
        taken[f"{m.get('name', '')}_max_out"] = (
            f"the output bound jm generates for {m.get('name', '')}()",
            "jm has emitted this since gh-1079 (for an array beside other"
            " params since gh-1998, for params beside an input since"
            " gh-2028), so drop the entry — the stub it declared is now"
            " jm's own.",
        )

    # The absorbable six come out last, so a source above can never
    # accidentally reserve one of them — the default teardown name is
    # `destroy`, which is exactly that case and would otherwise refuse the
    # pattern gh-131 made supported. One derivation, shared with
    # `builtin_owned_members`, so the name a method may claim and the name
    # whose glue is then suppressed cannot come to disagree.
    for name in absorbable_members(cfg, component):
        taken.pop(name, None)
    return taken


# -- gh-1512: the C identifiers a binding declares beside a user's params ---
#
# The member names above are one namespace a declaration can collide with.
# The other is inside each generated wrapper: a method's `--param y:double`
# is parsed into a C local called `y`, and the wrapper jm writes around it
# declares locals of its own. When the two agree on a name the tree does not
# compile -- `redefinition of 'y'` -- and `jm method` had exited 0.
#
# Measured over every param-bearing binding shape (object and module-object
# methods, module functions, init params; scalar, array, variable-output,
# out-param, borrow, nogil, status-return, error-negative), the collisions
# fall into five groups, each answered by the cheapest rule that holds:
#
# - `y`, a method wrapper's scalar result, is RENAMED to `_y` when a param
#   takes the name (:func:`result_local`). It is the one plausible param name
#   in the set, and renaming only on collision leaves every existing wrapper
#   byte-identical -- doppler keeps its method fragments as owned units, and
#   an unconditional rename would drift every one of them.
# - The wrapper's own C signature (`self`, `args`, `kwds`) and `tp_init`'s
#   keyword table (`kwlist`) are refused.
# - Every other local jm declares in a wrapper starts with `_` (`_kwlist`,
#   `_cap`, `_dims`, ...), so a leading underscore is refused outright: one
#   rule that also covers a local added later.
# - An array param `x` is marshalled through `x_obj` / `x_arr` / `x_raw` and
#   reaches C with a derived `x_len`, so a sibling named one of those is
#   refused. A scalar param `x` whose format char writes another width is
#   parsed into `x_raw`, and a `size_t` / `uint64_t` into `x_obj` as well
#   (gh-2220): those are refused too, as the parse slot's
#   `scalar_raw_locals` names them.
# - An out-buffer wrapper (`variable_output` or `out_type`) declares `out`,
#   `n_out`, `out_obj`, `out_arr`, `arr<N>` and `v<N>`, and a multi-output one
#   `out1..outN`; those are refused on those shapes ONLY. doppler's
#   `cvt.int_to_bin` has an out-param called `out`, which is legal on a shape
#   that declares no `out` of its own.
#
# `tests/test_gh1512_param_local_names.py` renders the shapes with sentinel
# param names and requires every identifier a wrapper declares to be claimed
# by one of these rules, so a local added later cannot arrive unreserved.
#
# gh-1525: the `kind = "handle" | "capsule" | "composer"` generators write
# their wrappers by hand-rolled emitters of their own, and those declare
# unprefixed locals the object face never does (a capsule create's `w` and
# `cap`, a handle method's `r` / `n_in` / `view`, a composer source's
# trailing `fs`). They reach the SAME rule through `declares`: each kind
# names, next to its emitter, the extra identifiers one wrapper declares,
# and `tests/test_gh1525_kind_arg_local_names.py` holds that list to the
# rendered C the same way.

#: The C parameters of every generated wrapper, `tp_init` included, and the
#: one unprefixed local `tp_init` declares (its keyword table).
WRAPPER_SIGNATURE = frozenset({"self", "args", "kwds", "kwlist"})

#: Locals an out-buffer wrapper declares beside the user's params. Plus two
#: numbered families, one per output: `arr<N>` and `v<N>`.
OUTBUF_LOCALS = frozenset({"out", "n_out", "out_obj", "out_arr"})
_OUTBUF_NUMBERED = ("arr", "v")

#: What jm appends to an ARRAY param's name: the locals it marshals the array
#: through, and the length it passes to C.
ARRAY_PARAM_SUFFIXES = ("_obj", "_arr", "_raw", "_len")


def _param_name_type(param) -> "tuple[str, str]":
    """``(name, type)`` of a CLI tuple, a `FnParam`, or a manifest table."""
    if isinstance(param, dict):
        return str(param.get("name", "")), str(param.get("type", ""))
    return str(param[0]), (str(param[1]) if len(param) > 1 else "")


#: The name a method binds its ``arg_type`` input to (gh-2027).
INPUT_NAME = "x"


def input_locals(arg_type: str) -> "frozenset[str]":
    """The C names a method's ``arg_type`` input claims in its binding.

    The input is not a param, so :func:`param_name_clash` never saw it, yet
    it is parsed into ``x`` and listed in the keyword table like one, and
    its derived locals follow the param rules: ``x_obj`` / ``x_arr`` /
    ``x_raw`` / ``x_len`` for an array, ``x_raw`` / ``x_obj`` for a scalar
    the format char cannot parse directly. ``void`` takes nothing.

    >>> sorted(input_locals("void"))
    []
    >>> sorted(input_locals("double"))
    ['x']
    >>> sorted(input_locals("float[]"))
    ['x', 'x_arr', 'x_len', 'x_obj', 'x_raw']
    """
    if not arg_type or arg_type == "void":
        return frozenset()
    from ._context._parse import scalar_raw_locals

    out = {INPUT_NAME}
    if arg_type.endswith("[]"):
        out.update(INPUT_NAME + suffix for suffix in ARRAY_PARAM_SUFFIXES)
    else:
        out |= scalar_raw_locals([(INPUT_NAME, arg_type)])
    return frozenset(out)


def result_local(params) -> str:
    """The C name a method wrapper stores its scalar result in.

    ``y`` unless a param already is ``y``; then ``_y``, which no param can be
    (a leading underscore is refused by :func:`param_name_clash`).

    >>> result_local([("x", "double")])
    'y'
    >>> result_local([{"name": "y", "type": "double"}])
    '_y'
    """
    names = {_param_name_type(p)[0] for p in params or ()}
    return "_y" if "y" in names else "y"


def param_name_clash(
    name: str,
    params,
    *,
    outbuf: bool = False,
    multi_output: bool = False,
    declares: "frozenset[str]" = frozenset(),
    arg_type: str = "void",
) -> "str | None":
    """Why *name* cannot be a param of this binding, or ``None``.

    Parameters
    ----------
    name
        The declared param name.
    params
        Every param of the same binding (CLI tuples, `FnParam`s or manifest
        tables), *name*'s own entry included: the siblings decide which
        derived names are taken.
    outbuf
        The binding writes a jm-allocated output buffer (`variable_output`
        or `out_type`).
    multi_output
        The binding returns extra outputs through `out1..outN`.
    declares
        Further identifiers this one wrapper declares beside its params --
        the locals a module kind's own emitter writes (gh-1525), already
        spelled out, derived names included (a handle's ``x_raw``).
    arg_type
        The method's own input type (gh-2027). A method that is not
        ``void`` reads its input as ``x``, so a param named ``x`` or one of
        the names the input expands to is a second declaration of it.

    Returns
    -------
    str or None
        The reason, phrased to follow "collides with the generated C
        binding:"; ``None`` when the name is free.

    Examples
    --------
    >>> ps = [("x", "float[]"), ("x_len", "size_t")]
    >>> param_name_clash("x_len", ps)
    "'x_len' is the length jm passes to C for array param 'x'; name it 'x_nbits' or 'x_count' instead"
    >>> param_name_clash("out", [("out", "float[]")]) is None
    True
    >>> param_name_clash("out", [("out", "int")], outbuf=True) is None
    False
    >>> param_name_clash("y", [("y", "double")]) is None
    True
    >>> param_name_clash("w", [("w", "double")], declares=frozenset({"w"}))
    "'w' is a local the generated wrapper declares"
    >>> param_name_clash("x", [("x", "double")], arg_type="float")[:38]
    "'x' is a local this method's input use"
    >>> param_name_clash("x", [("x", "double")]) is None
    True
    """
    if name in WRAPPER_SIGNATURE:
        return (
            f"'{name}' is a C parameter of the wrapper jm generates"
            " (self, args, kwds) or its keyword table (kwlist)"
        )
    if name.startswith("_"):
        return (
            f"'{name}' starts with '_', the namespace jm's generated locals"
            " use"
        )
    for other, otype in map(_param_name_type, params or ()):
        if other == name or not otype.endswith("[]"):
            continue
        for suffix in ARRAY_PARAM_SUFFIXES:
            if name == other + suffix:
                what = (
                    "the length jm passes to C"
                    if suffix == "_len"
                    else "a local jm marshals"
                )
                # The rename advice matches gh-1002's init-param refusal.
                return (
                    f"'{name}' is {what} for array param '{other}';"
                    f" name it '{other}_nbits' or '{other}_count' instead"
                )
    # gh-2220: a scalar derives locals too, on every face -- `<x>_raw` where
    # its format char writes another width (gh-1952 / gh-2144), and `<x>_obj`
    # where it parses as an object (`size_t`, `uint64_t`). The parse slot's
    # own answer, so the rule cannot drift from what it declares. An enum
    # param parses its choice string instead and derives neither.
    from ._context._parse import scalar_raw_locals

    for param in params or ():
        other, otype = _param_name_type(param)
        if other == name or (isinstance(param, dict) and param.get("enum")):
            continue
        if name in scalar_raw_locals([(other, otype)]):
            return f"'{name}' is a local jm parses scalar param '{other}' into"
    if outbuf and (
        name in OUTBUF_LOCALS
        or any(_numbered(name, stem) for stem in _OUTBUF_NUMBERED)
    ):
        return (
            f"'{name}' is a local of the output buffer this binding allocates"
        )
    if multi_output and _numbered(name, "out"):
        return f"'{name}' is one of the extra outputs this binding returns"
    if name in declares:
        return f"'{name}' is a local the generated wrapper declares"
    if name in input_locals(arg_type):
        return (
            f"'{name}' is a local this method's input uses: its arg_type"
            f" '{arg_type}' is read as '{INPUT_NAME}'. Name the param"
            f" something else, or make the input a param (arg_type void)"
        )
    return None


def _numbered(name: str, stem: str) -> bool:
    """``name`` is ``stem`` followed by digits only (``arr0``, ``out12``)."""
    return name.startswith(stem) and name[len(stem) :].isdigit()


def require_param_names(
    owner: str,
    params,
    *,
    outbuf: bool = False,
    multi_output: bool = False,
    declares: "frozenset[str]" = frozenset(),
    arg_type: str = "void",
) -> None:
    """Exit 1 when a param of *owner* collides with a name jm's C declares.

    Called by every command that renders a binding from params -- `jm
    method`, `jm function`, and object creation for its init params --
    before any C is written, so `apply`'s replay meets the same refusal as
    the command line. The handle, capsule and composer module kinds call it
    from their ``materialize``, before the first file is written, passing
    their own wrapper's locals as *declares* (gh-1525).
    """
    import sys

    for param in params or ():
        name = _param_name_type(param)[0]
        why = param_name_clash(
            name,
            params,
            outbuf=outbuf,
            multi_output=multi_output,
            declares=declares,
            arg_type=arg_type,
        )
        if why:
            print(
                f"error: {owner}: param '{name}' collides with the"
                f" generated C binding: {why}.\n  Rename the param; the"
                " wrapper jm would write around it does not compile.",
                file=sys.stderr,
            )
            sys.exit(1)


def require_scope_names(scopes) -> None:
    """:func:`require_param_names` over a module kind's ``arg_scopes``.

    Each scope is ``(owner, C function, params, declares)``: one generated
    wrapper whose C locals the manifest names become, and the identifiers
    that wrapper declares beside them. `_handle`, `_capsule` and
    `_composer` call this from their ``materialize``, before the first file
    is written (gh-1525).
    """
    for owner, _fn, params, declares in scopes:
        require_param_names(owner, params, declares=declares)
