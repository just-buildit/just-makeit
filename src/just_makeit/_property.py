"""
_property.py — `just-makeit property` command.

Adds a read-only (or read-write) Python property to an existing object:

    just-makeit property nco phase --module dsp --type uint32_t
    just-makeit property buffer dropped --type size_t              # standalone

Properties use PyGetSetDef (tp_getset) and do NOT add C state — they expose
computed or internally-managed values. The getter stub calls:

    <<component>>_get_<<prop>>(self->handle)

which the user implements however they like (read from state, compute, etc.).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from . import _config as C
from ._keys import truthy
from ._links import lexical
from . import _csym as CSYM
from . import _glue
from . import _linkcheck
from . import _types as T
from . import _incpath as INC
from ._context._diagnostics import (
    getter_prototype,
    property_getter_raise,
    setter_return_type,
)
from ._context._methods import (
    validate_container_property,
    validate_json_property,
    validate_property_error,
)
from ._init import (
    _inject_decls_into_core_h,
    _inject_struct_field,
    declared_return,
)
from ._keys import is_set
from . import _links as LK


#: How a property spells an enum, for `T.enum_spelling_hint` (gh-2652): the
#: command-line sugar, its canonical flags, and the manifest row both write.
ENUM_PROPERTY_USE = (
    "--type enum:<enum>\n"
    "  (the same as --type int --enum <enum>; in the manifest,\n"
    '  type = "int" and enum = "<enum>" on the [[<obj>.properties]] row)'
)


def enum_type_flag(ctype: str, enum: str) -> "tuple[str, str]":
    """Rewrite ``--type enum:<name>`` to ``--type int --enum <name>``.

    gh-2652. An init_param spells an enum in its type (``enum:<name>``); a
    property spells it ``type = "int"`` plus ``enum = "<name>"`` (gh-519),
    because the generated getter indexes the named ``[[enum]]`` table and
    the C side keeps the int. doppler wrote the init_param spelling on
    ``jm property`` -- the reasonable guess, one table over -- and was
    refused. This makes that spelling a command-line synonym for the
    property's own: it is resolved here, once, before `run` sees anything,
    so the property code path, the manifest row it writes and what
    ``jm script`` replays are exactly those of ``--type int --enum
    <name>``. The manifest keeps the canonical form; a hand-written
    ``type = "enum:<name>"`` row is still refused by `run`, naming that
    form (gh-2664 tracks accepting it there too).

    Parameters
    ----------
    ctype : str
        The ``--type`` value as given.
    enum : str
        The ``--enum`` value as given, ``""`` when absent.

    Returns
    -------
    tuple of str
        ``(ctype, enum)`` to hand to `run`. Unchanged unless *ctype* is a
        non-empty ``enum:<name>`` reference. An empty ``enum:`` is left
        alone, so `run` refuses it with the hint naming the forms.

    Raises
    ------
    SystemExit
        When ``--enum`` names a different enum than the ``enum:`` type --
        the two flags would each claim the property, and silently picking
        one is the foot-gun.

    Examples
    --------
    >>> enum_type_flag("enum:win", "")
    ('int', 'win')
    >>> enum_type_flag("enum:win", "win")
    ('int', 'win')
    >>> enum_type_flag("double", "")
    ('double', '')
    >>> enum_type_flag("enum:", "")
    ('enum:', '')
    """
    if not T.is_enum_ref(ctype) or not T.enum_ref_name(ctype):
        return ctype, enum
    name = T.enum_ref_name(ctype)
    if enum and enum != name:
        print(
            f"error: --type '{ctype}' and --enum '{enum}' name two "
            f"different enums.\nGive one: --type enum:{name} is the same "
            f"as --type int --enum {name}.",
            file=sys.stderr,
        )
        sys.exit(1)
    return "int", name


def discarded_setter_status(root: Path, cfg: dict) -> "list[str]":
    """Each setter whose C status the generated binding would throw away.

    gh-2302, the converse of gh-2182. A writable property declaring no
    ``error`` gets a binding that calls its C setter as a bare statement,
    because `setter_return_type` says ``void``. When the header already
    declares that setter returning something else -- an author's ``int``
    status, written before gh-2182 made a refusing setter declarable -- the
    call compiles and the status is dropped: the assignment succeeds in
    Python while C refused the value. A module object's header is only ever
    added to (gh-627), so its declaration stays as written; a standalone
    one's is rewritten to ``void`` and no longer matches its definition.

    The properties asked are the ones whose binding calls a C setter, the
    set `validate_property_error` accepts ``error`` on: writable, not
    ``field``, and not named for a state field (whose accessor jm declares
    ``void``). How the GETTER is backed does not matter: an ``expr`` getter
    still has a C setter.

    Refused, naming the property and the declaration. The fix is the
    manifest's: declare ``error`` (gh-2182), or make the C setter ``void``.
    Only this direction: ``error`` over a ``void`` declaration is how a
    property adopts gh-2182, and `apply` writes the ``int`` there.

    Returns
    -------
    list of str
        One message per setter, empty when none is dropped. A header that is
        absent, or does not declare the setter yet, is not a finding.
    """
    out = []
    for comp in C.components(cfg):
        state = frozenset(n for n, _, _ in C.state_vars(cfg, comp))
        props = [
            p
            for p in C.properties(cfg, comp)
            if truthy(p.get("writable"))
            and not truthy(p.get("field"))
            and p["name"] not in state
            and setter_return_type(p) == "void"
        ]
        if not props:
            continue
        try:
            text = INC.core_h(root, comp, cfg).read_text(encoding="utf-8")
        except OSError:
            continue
        for p in props:
            fn = CSYM.property_setter(CSYM.stem(cfg, comp), p["name"])
            msg = _dropped_status_msg(
                f"`{comp}.{p['name']}` is writable and",
                "property",
                fn,
                INC.core_rel(comp, cfg),
                declared_return(text, fn),
            )
            if msg:
                out.append(msg)
    return out + discarded_kind_setter_status(root, cfg)


def _dropped_status_msg(
    row: str, what: str, fn: str, header: str, ret: "str | None"
) -> str:
    """The refusal for setter *fn*, or ``""`` when its status is not dropped.

    The one predicate `discarded_setter_status` (an object's property) and
    `discarded_kind_setter_status` (a kind module's row) share: *ret* is
    what *header* declares *fn* returning, and only a return that is not
    ``void`` is a status the binding's bare call would throw away. ``None``
    (no declaration) is not a finding.

    Examples
    --------
    >>> _dropped_status_msg("`m.q` is", "row", "m_set", "h.h", "void")
    ''
    >>> _dropped_status_msg("`m.q` is", "row", "m_set", "h.h", "void *")[:20]
    '`m.q` is declares no'
    """
    # `void` not followed by `*`, anywhere in the prefix: an attribute or a
    # macro may sit between it and the name (`void JM_HOT`, `void
    # __attribute__((nonnull))`), and only `void *` returns something.
    if ret is None or re.search(r"\bvoid\b(?!\s*\*)", ret):
        return ""
    return (
        f"{row} declares no `error`,"
        f" so its binding calls {fn}() as a bare statement, but"
        f" {header} declares it returning"
        f" `{ret}`: the status would be discarded, and an"
        " assignment C refused would succeed in Python. Declare"
        f" `error` on the {what} (gh-2182) so the binding raises"
        f" on a nonzero return, or make {fn}() return void"
        " (gh-2302, gh-2813)."
    )


def _kind_setter_rows(cfg: dict) -> "list[tuple]":
    """``(where, header, setter fn, row)`` for each kind-face setter row.

    Every manifest row whose setter is the author's C function and which
    can declare ``error`` (`SETTER_ERROR_KEYS`, gh-2214): a handle getter
    field's ``writable_fn``, a capsule module's writable property
    (``<backing>_set_<name>``) and a composer setting's ``setter_fn``.
    *header* is the include spelling the module's binding uses.
    """
    out = []
    for mod in C.modules(cfg):
        kind = C.module_kind(cfg, mod)
        if kind == "handle":
            header = C.handle_header_resolved(cfg, mod)
            for g in C.handle_getters(cfg, mod):
                for f in g.get("fields", []):
                    if f.get("writable_fn"):
                        out.append(
                            (
                                f"`{mod}.{f['name']}` (a handle field)"
                                " names a writable_fn and",
                                header,
                                f["writable_fn"],
                                f,
                            )
                        )
            continue
        if kind not in ("capsule", "composer"):
            continue
        backing = C.capsule_backing(cfg, mod)
        header = C.capsule_header(cfg, mod) or INC.core_include(backing, cfg)
        if kind == "capsule":
            sym = CSYM.backing_stem(cfg, backing)
            for p in C.module_properties(cfg, mod):
                if truthy(p.get("writable")):
                    out.append(
                        (
                            f"`{mod}.{p['name']}` (a capsule property)"
                            " is writable and",
                            header,
                            CSYM.property_setter(sym, p["name"]),
                            p,
                        )
                    )
        else:
            for st in C.composer_settings(cfg, mod):
                out.append(
                    (
                        f"`{mod}.{st['name']}` (a composer setting)"
                        " names a setter_fn and",
                        header,
                        st["setter_fn"],
                        st,
                    )
                )
    return out


def _header_closure(root: Path, spelling: str) -> str:
    """The text of header *spelling* and every project header it includes.

    A setter's prototype may sit in a header the backing one includes, as
    the compiler would find it: quoted includes only, resolved beside the
    including file then under the ``-I`` root, each read once. A header
    that is absent contributes nothing.
    """
    from ._object import _LOCAL_INCLUDE_RE, _resolve_quoted_include

    inc = lexical(INC.inc_dir(root))
    first = lexical(INC.resolve(root, spelling))
    seen, todo, parts = set(), [first], []
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        parts.append(text)
        for rel in _LOCAL_INCLUDE_RE.findall(text):
            nxt = _resolve_quoted_include(inc, path.parent, rel)
            if nxt is not None:
                todo.append(nxt)
    return "\n".join(parts)


def discarded_kind_setter_status(root: Path, cfg: dict) -> "list[str]":
    """Each kind-face setter whose C status the binding would discard.

    gh-2813, `discarded_setter_status` for the faces gh-2214 gave
    ``error`` / ``error_message``: a handle field's ``writable_fn``, a
    capsule module's writable property, a composer setting's
    ``setter_fn``. A row declaring no ``error`` is called as a bare
    statement; when the backing header declares that function returning a
    status, the assignment C refused succeeds in Python. jm writes none of
    these prototypes, so the header the row's module names (and the
    project headers it includes) is read, through the one predicate the
    object face uses (`_dropped_status_msg`). Refused before anything is
    written, naming the row and the two ways out.

    Returns
    -------
    list of str
        One message per row, empty when none is dropped.
    """
    out = []
    cache: "dict[str, str]" = {}
    for where, header, fn, row in _kind_setter_rows(cfg):
        if setter_return_type(row) != "void":
            continue
        text = cache.setdefault(header, _header_closure(root, header))
        msg = _dropped_status_msg(
            where, "row", fn, header, declared_return(text, fn)
        )
        if msg:
            out.append(msg)
    return out


def getter_shape_mismatch(root: Path, cfg: dict) -> "list[str]":
    """Each C getter whose declared shape is not the one the binding calls.

    gh-2538. A computed property's binding calls
    ``<stem>_get_<p>(self->handle)`` -- or, under ``getter_status``,
    ``<stem>_get_<p>(self->handle, &value)``. Moving a property between the
    two leaves the author's declaration (and definition) in the old shape:
    a module object's header is only ever added to (gh-627), and a
    standalone one's definition in the sacred ``_core.c`` is never
    rewritten. The build then fails on a call jm generated, naming a
    function whose signature jm did not tell anyone to change.

    Refused before anything is written, naming the property and the
    prototype to write: the declaration and the definition are the
    author's to change. Without ``getter_status`` only jm's status shape (an
    ``int`` and a trailing pointer) is a finding: any other signature is the
    author's, kept as written (gh-627). Not the setter's ``void`` -> ``int`` move:
    `discarded_setter_status` documents that `apply` writes the ``int``
    there as the way a property adopts ``error`` (gh-2302). Read through `_init.existing_decl`, the one by-name
    prototype lookup; an absent declaration is not a finding (`apply`
    declares it). The properties asked are the ones whose getter is a C
    call jm declares: no ``field`` / ``expr`` / ``buf_field`` /
    ``capsule``, a scalar type, not a state field's name.

    Returns
    -------
    list of str
        One message per getter, empty when every declaration fits.
    """
    from ._init import existing_decl

    out = []
    for comp in C.components(cfg):
        state = frozenset(n for n, _, _ in C.state_vars(cfg, comp))
        props = [
            p
            for p in C.properties(cfg, comp)
            if not any(
                is_set(p, k) for k in ("field", "expr", "buf_field", "capsule")
            )
            and str(p.get("type", "")) in T._CTYPE_META
            and p["name"] not in state
        ]
        if not props:
            continue
        try:
            text = INC.core_h(root, comp, cfg).read_text(encoding="utf-8")
        except OSError:
            continue
        stem = CSYM.stem(cfg, comp)
        for p in props:
            fn = CSYM.property_getter(stem, p["name"])
            pat = existing_decl(text, fn)
            if pat is None:
                continue
            params = pat.search(text).group(0).split(fn, 1)[1]
            if truthy(p.get("getter_status")):
                # The status call passes two arguments; one is too few.
                wrong = "," not in params
            else:
                # Only jm's OTHER shape -- an int, then `T *out` -- is a
                # status getter left behind. Any other signature is the
                # author's own (gh-627 keeps it as written).
                wrong = bool(
                    re.search(r",[^,]*\*\s*\w*\s*\)\s*;\s*$", params)
                ) and re.search(r"\bint$", declared_return(text, fn) or "")
            if not wrong:
                continue
            want = getter_prototype(p, fn, stem, str(p["type"]))
            out.append(
                f"`{comp}.{p['name']}` "
                + (
                    "declares getter_status"
                    if truthy(p.get("getter_status"))
                    else "does not declare getter_status"
                )
                + f", so its binding calls {fn}() as `{want}`, but"
                f" {INC.core_rel(comp, cfg)} declares it in the other"
                " shape. Change the declaration and its definition to"
                f" `{want};` (gh-2538)."
            )
    return out


def plain_accessor_decls(
    object_name: str,
    prop_name: str,
    ctype: str,
    writable: bool,
    *,
    csym: str,
    setter_type: str = "void",
    getter_status: bool = False,
) -> list[str]:
    """Prototypes for a plain getter/setter-backed property.

    The declarations a ``[[<obj>.properties]]`` entry adds to the public C API
    when nothing else backs it — no ``field``, ``expr``, ``buf_field`` or
    container/codec, each of which is declared differently (or by the user).

    Shared by :func:`run` and ``_apply`` (gh-627): apply has to inject the
    same prototypes when a property arrives by manifest rather than by CLI, and
    two copies of a signature rule is how they drift.

    *setter_type* is what the setter returns,
    `_context._diagnostics.setter_return_type` of the entry: ``int`` for a
    property declaring ``error``, whose binding tests the return (gh-2182).

    Examples
    --------
    >>> plain_accessor_decls("acc", "alpha", "double", True, csym="acc",
    ...                      setter_type="int")[1]
    'int acc_set_alpha(acc_state_t *state, double val);'

    A ``json`` property's getter returns the malloc'd text the binding parses
    and frees (gh-2347):

    >>> plain_accessor_decls("rd", "meta", "json", False, csym="rd")
    ['char *rd_get_meta(const rd_state_t *state);']

    *getter_status* is the entry's ``getter_status`` (gh-2538): the getter
    returns an ``int`` status and writes the value through ``out``, the
    prototype `_context._diagnostics.getter_prototype` answers for every
    writer:

    >>> plain_accessor_decls("cor", "eta", "double", False, csym="cor",
    ...                      getter_status=True)
    ['int cor_get_eta(const cor_state_t *state, double *out);']
    """
    disp = ctype
    if T.is_json_type(ctype):
        # `char *` already ends in the star, so no separating space.
        return [
            f"{T.JSON_GETTER_CTYPE}{CSYM.property_getter(csym, prop_name)}"
            f"(const {csym}_state_t *state);"
        ]
    getter = getter_prototype(
        {"getter_status": getter_status},
        CSYM.property_getter(csym, prop_name),
        csym,
        disp,
    )
    decls = [f"{getter};"]
    if writable:
        decls.append(
            f"{setter_type} {CSYM.property_setter(csym, prop_name)}"
            f"({csym}_state_t *state, {disp} val);"
        )
    return decls


def buffer_status_decls(p: dict, *, csym: str) -> list[str]:
    """The prototype a buffer-view property's ``getter_status`` adds.

    gh-2543. A ``buf_field`` property's binding views the buffer member
    directly, so it has no getter; under ``getter_status`` it first calls
    ``int <stem>_<prop>_status(const <stem>_state_t *state)`` and raises on
    a non-zero return. Shared by :func:`run` and ``_apply``, as
    :func:`plain_accessor_decls` is, through the one prototype
    (`_context._diagnostics.getter_prototype`) the rendered header uses.

    >>> buffer_status_decls({"name": "c", "buf_field": "corr",
    ...                      "getter_status": True}, csym="dp_cor")
    ['int dp_cor_c_status(const dp_cor_state_t *state);']
    >>> buffer_status_decls({"name": "c", "buf_field": "corr"}, csym="dp_cor")
    []
    """
    if not (p.get("buf_field") and truthy(p.get("getter_status"))):
        return []
    fn = CSYM.status_reader(csym, p)
    return [f"{getter_prototype(p, fn, csym, str(p.get('type', '')))};"]


_PROTO_RE = re.compile(
    r"^(?P<ret>.*?\S)\s*\b(?P<name>[A-Za-z_]\w*)\((?P<params>.*)\);$"
)


def accessor_stub(decl: str) -> str:
    """A placeholder DEFINITION for the prototype *decl* jm just declared.

    gh-1303. A property backed by plain C accessors had its prototypes
    injected and its binding wired, and no body anywhere -- so `jm property o
    level --type double` left a project that built (a shared object links with
    undefined symbols) and then failed ``make test`` at import with
    ``undefined symbol: o_get_level``. Every valid CLI sequence is meant to
    produce a green project, and `jm method` already honours that by appending
    a no-op stub; accessors were the member kind that did not.

    The body is a no-op, marked the way every jm stub is so an author (and
    `jm regenerate`) can tell it from theirs: parameters ``(void)``-ed, and a
    zero of the return type -- the registered zero for a known scalar, ``NULL``
    for a pointer, a compound literal otherwise.

    Examples
    --------
    >>> print(accessor_stub("double o_get_level(const o_state_t *state);"))
    /* <<IMPLEMENT: o_get_level>> */
    double
    o_get_level(const o_state_t *state)
    {
        (void)state;
        return 0.0; /* placeholder */
    }
    <BLANKLINE>
    >>> print(accessor_stub(
    ...     "const char *o_tags_key(const o_state_t *state, size_t i);"
    ... ).splitlines()[5])
        return NULL; /* placeholder */
    """
    m = _PROTO_RE.match(decl.strip())
    if not m:
        raise ValueError(f"not a prototype jm emits: {decl!r}")
    ret, name, params = m["ret"], m["name"], m["params"]
    names = [
        re.findall(r"[A-Za-z_]\w*", p)[-1]
        for p in params.split(",")
        if p.strip() and p.strip() != "void"
    ]
    body = ["    " + " ".join(f"(void){n};" for n in names)] if names else []
    if ret != "void":
        if ret.endswith("*"):
            zero = "NULL"
        elif ret in T._CTYPE_META:
            zero = T._CTYPE_META[ret]["zero"]
        else:
            zero = f"({ret}){{0}}"
        body.append(f"    return {zero}; /* placeholder */")
    return (
        f"/* <<IMPLEMENT: {name}>> */\n{ret}\n{name}({params})\n{{\n"
        + "".join(line + "\n" for line in body)
        + "}\n"
    )


def scaffold_accessor_bodies(
    root: Path, object_name: str, decls: "list[str]"
) -> None:
    """Append a stub for each accessor in *decls* that nothing defines yet.

    "Nothing" is asked the way gh-1294's splice asks it -- the component's
    ``_core.c``, every other ``.c`` it owns and its sacred ``_core.h``
    (`_apply.component_core_sources`, gh-1328) -- so an accessor already
    written ``static inline`` in the header, or in a vendored source beside
    the core, never gets a second definition.

    A header-only component (gh-1311) gets its body ``static inline`` in the
    header, through the same `_init.append_component_body` `jm method` uses.
    The caller writes bodies BEFORE declarations for that reason: the
    declaration pass skips a symbol the header already defines (gh-468), and
    a non-static prototype ahead of a ``static inline`` definition does not
    compile.
    """
    from ._apply import _defines, component_core_sources
    from ._init import append_component_body

    header_only = C.is_header_only(C.load(root), object_name)
    core_c = INC.src_path(root, object_name) / f"{object_name}_core.c"
    if not header_only and not LK.exists(
        core_c,
        LK.check(
            "whether a path scaffold_accessor_bodies asks about is there"
        ),
    ):
        return
    for decl in decls:
        name = _PROTO_RE.match(decl.strip())["name"]
        sources = [
            core_c.read_text(encoding="utf-8")
            if LK.exists(
                core_c,
                LK.check(
                    "whether a path scaffold_accessor_bodies asks about is there"
                ),
            )
            else "",
            *component_core_sources(root, object_name),
        ]
        if any(_defines(src, name) for src in sources):
            continue
        append_component_body(
            root, object_name, accessor_stub(decl), header_only=header_only
        )


@_linkcheck.after
def run(
    root: Path,
    object_name: str,
    prop_name: str,
    module: str | None,
    ctype: str,
    writable: bool,
    field: bool = False,
    buf_field: str = "",
    len_field: str = "n",
    valid_field: str = "",
    expr: str = "",
    doc: str = "",
    view: str = "",
    enum: str = "",
    value_type: str = "",
    count_fn: str = "",
    key_fn: str = "",
    value_fn: str = "",
    codec: str = "",
    entry_fn: str = "",
    capsule: str = "",
    capsule_type: str = "",
    entry_type: str = "",
    type_field: str = "",
    count_field: str = "",
    value_field: str = "",
    error: str = "",
    error_message: str = "",
    py_type: str = "",
    getter_status: bool = False,
    getter_error: str = "",
    getter_error_message: str = "",
) -> None:
    # gh-625: `jm object` and `jm function` rejected this and these two did
    # not, so `jm property thing level:double` — the shape muscle memory
    # produces, since every --state/--param flag is colon-delimited — wrote
    # `level:double` into the sacred header and exited 0.
    C.require_name(prop_name, "property")
    cfg_path = root / C.FILENAME
    if not LK.exists(
        cfg_path, LK.check("whether a path run asks about is there")
    ):
        print(
            f"error: no {C.FILENAME} found in {root}.\nRun 'just-makeit new' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-543: a container property's `type` names a Python container, not a C
    # type, so it is deliberately absent from _CTYPE_META.
    container = T.is_container_type(ctype)
    # gh-2347: `json` names how the value crosses (JSON text), not a C type.
    is_json = T.is_json_type(ctype)
    if (
        not container
        and not is_json
        and not buf_field
        and not expr
        and not capsule  # gh-788: a capsule names no C type; it is opaque
        and ctype not in T._CTYPE_META
    ):
        supported = ", ".join(
            sorted(T._CTYPE_META) + list(T.CONTAINER_KINDS) + [T.JSON_KIND]
        )
        # gh-2652: an enum spelling names the property form that works.
        # `--type enum:<name>` itself never gets here from the command line
        # (`enum_type_flag` rewrote it); from `jm apply` it is a manifest
        # row, so both spellings are given.
        print(
            f"error: unsupported --type '{ctype}'.\nSupported: {supported}"
            + T.enum_spelling_hint(ctype, ENUM_PROPERTY_USE),
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-543: the container accessors are only meaningful on a container, and
    # a silently-ignored flag is the foot-gun this project keeps paying for.
    if not container:
        for flag, val in (
            ("--value-type", value_type),
            ("--count-fn", count_fn),
            ("--key-fn", key_fn),
            ("--value-fn", value_fn),
        ):
            if val:
                kinds = ", ".join(T.CONTAINER_KINDS)
                print(
                    f"error: {flag} applies only to a container property. "
                    f"Pass --type with one of: {kinds}",
                    file=sys.stderr,
                )
                sys.exit(1)

    # gh-543: reject an incoherent container declaration before anything is
    # printed or written, for the same reason the enum check below runs early.
    if container:
        try:
            validate_container_property(
                object_name,
                {
                    "name": prop_name,
                    "type": ctype,
                    "value_type": value_type,
                    "key_fn": key_fn,
                    "writable": writable,
                    "field": field,
                    "buf_field": buf_field,
                    "expr": expr,
                    "enum": enum,
                },
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            sys.exit(1)

    # gh-2347: a json property's coherence, and `py_type` on any other kind,
    # refused before the manifest is written -- the check every render runs.
    try:
        validate_json_property(
            object_name,
            {
                "name": prop_name,
                "type": ctype,
                "py_type": py_type,
                "writable": writable,
                "field": field,
                "buf_field": buf_field,
                "expr": expr,
                "enum": enum,
                "codec": codec,
                "capsule": capsule,
                "value_type": value_type,
                "count_fn": count_fn,
                "key_fn": key_fn,
                "value_fn": value_fn,
                "entry_fn": entry_fn,
                "error": error,
                "error_message": error_message,
                "getter_status": getter_status,  # gh-2538
                "getter_error": getter_error,  # gh-2543
                "getter_error_message": getter_error_message,
            },
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)

    cfg = C.load(root)
    # gh-1591: the stem every derived accessor name below starts with.
    csym = CSYM.stem(cfg, object_name)

    # gh-2182: a refusing setter needs a C setter call to test, and gh-2538 a
    # failing getter a C getter call. Refused here, before the manifest is
    # written, by the check every render runs.
    validate_property_error(
        object_name,
        {
            "name": prop_name,
            "type": ctype,
            "writable": writable,
            "field": field,
            "expr": expr,
            "buf_field": buf_field,
            "capsule": capsule,
            "error": error,
            "error_message": error_message,
            "getter_status": getter_status,
            "getter_error": getter_error,  # gh-2543
            "getter_error_message": getter_error_message,
        },
        frozenset(n for n, _, _ in C.state_vars(cfg, object_name)),
        csym=csym,
    )
    # gh-1321: a header-only component has no `_core.c`, so the guidance below
    # must not send the author there. The getter/setter bodies are the
    # author's either way; only the file named changes.
    _body_file = (
        INC.core_rel(object_name, cfg)
        if C.is_header_only(cfg, object_name)
        else INC.src_rel(object_name, f"{object_name}_core.c", cfg)
    )

    # gh-519: an `enum` property presents its C int as the [[enum]] string on
    # the Python side. Validate the name *before* the manifest is written, so
    # a typo is a jm diagnostic rather than an undeclared `_enum_<typo>`
    # identifier surfacing in the user's compiler with the TOML already dirty.
    if enum:
        known = C.enums(cfg)
        if enum not in known:
            names = ", ".join(sorted(known)) or "(none declared)"
            print(
                f"error: unknown enum '{enum}'. Declare it as a top-level "
                f"[[enum]] with that name.\nKnown enums: {names}",
                file=sys.stderr,
            )
            sys.exit(1)
        if buf_field:
            print(
                "error: --enum and --buf-field are mutually exclusive — an "
                "array of enum strings has no decoded form.",
                file=sys.stderr,
            )
            sys.exit(1)

    # Resolve component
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
        cfg, module, f"add property '{prop_name}' to '{object_name}'"
    )

    # gh-504: --view retargets the property onto a VIEW of the object (a view
    # can ADD a property the parent lacks, or OVERRIDE a parent property of the
    # same name). Views are module-only.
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
                f"error: no view '{view}' on object '{object_name}'. "
                f"Create it first with 'just-makeit view {object_name} {view} "
                f"--module {module} --create-fn <fn>'.",
                file=sys.stderr,
            )
            sys.exit(1)
        if prop_name in C.view_exclude_properties(view_entry):
            print(
                f"error: property '{prop_name}' is both excluded and added on "
                f"view '{view}' — that is contradictory. Drop it from "
                f"--exclude-property, or don't add it.",
                file=sys.stderr,
            )
            sys.exit(1)

    # Check for duplicate property name. For a view, dup-check against the
    # VIEW's own properties: an override intentionally shares a parent name, so
    # only a collision with the view's own list is the error.
    if view_entry is not None:
        existing = [p["name"] for p in C.view_properties(view_entry)]
        target = f"view '{view}'"
    else:
        existing = [p["name"] for p in C.properties(cfg, object_name)]
        target = f"'{object_name}'"
    if prop_name in existing:
        print(
            f"error: property '{prop_name}' already exists on {target}.",
            file=sys.stderr,
        )
        sys.exit(1)

    pkg = C.project_name(cfg)

    print(
        f"just-makeit: adding property '{prop_name}' to {target}"
        + (f" in module '{module}'" if module else "")
    )
    print()

    # Update config
    prop_entry: dict = {"name": prop_name, "type": ctype}
    if doc:
        prop_entry["doc"] = doc
    if writable:
        prop_entry["writable"] = True
    if field:
        prop_entry["field"] = True
    if error:
        prop_entry["error"] = error  # gh-2182
    if error_message:
        prop_entry["error_message"] = error_message
    if getter_status:
        prop_entry["getter_status"] = True  # gh-2538
    if getter_error:
        prop_entry["getter_error"] = getter_error  # gh-2543
    if getter_error_message:
        prop_entry["getter_error_message"] = getter_error_message
    if buf_field:
        prop_entry["buf_field"] = buf_field
        prop_entry["len_field"] = len_field
    if valid_field:
        prop_entry["valid_field"] = valid_field
    if expr:
        prop_entry["expr"] = expr
    if enum:
        prop_entry["enum"] = enum
    if py_type:
        prop_entry["py_type"] = py_type  # gh-2347
    if capsule:
        # gh-788: the PyCapsule name the pointer is published under. It is
        # the same string gh-432's capsule-typed params unwrap with, and the
        # two must agree exactly or PyCapsule_GetPointer returns NULL.
        prop_entry["capsule"] = capsule
        # gh-1235: the C type the capsule lends. Optional -- an object
        # publishing the default `self->handle` lends its own
        # `<comp>_state_t *`, which a consumer can infer. It is only when
        # `expr` reaches a member that the pointer becomes something no
        # consumer can name, and `resolve_object_ref` refuses that case
        # (gh-1234) unless this says what it is.
        if capsule_type:
            prop_entry["capsule_type"] = capsule_type
    if container:
        # Only record what was actually asked for; the render layer supplies
        # the defaults, so an unspecified accessor stays unspecified in the
        # manifest rather than freezing today's naming into the project.
        if value_type:
            prop_entry["value_type"] = value_type
        for key, val in (
            ("count_fn", count_fn),
            ("key_fn", key_fn),
            ("value_fn", value_fn),
            # gh-554: a codec property decodes via a generated helper over an
            # entry_fn cursor — no hand value_fn. These carry the codec ref and
            # the entry struct's field names.
            ("codec", codec),
            ("entry_fn", entry_fn),
            ("entry_type", entry_type),
            ("type_field", type_field),
            ("count_field", count_field),
            ("value_field", value_field),
        ):
            if val:
                prop_entry[key] = val
    # gh-2543: an accessor this property derives must not be a declared
    # method's C function, the object's or a view's -- refused before the
    # manifest is written.
    _clash = CSYM.member_clashes(
        cfg,
        object_name,
        add_property=(prop_entry, view or None),
    )
    if _clash:
        print("error: " + "\n".join(_clash), file=sys.stderr)
        sys.exit(1)
    from ._builtins import member_name_errors

    _twice = member_name_errors(
        cfg, object_name, add_property=(prop_entry, view or None)
    )
    if _twice:
        print("error: " + "\n".join(_twice), file=sys.stderr)
        sys.exit(1)
    if view_entry is not None:
        C.add_view_property(cfg, object_name, view, prop_entry)
    else:
        C.add_property(cfg, object_name, prop_entry)
    C.save(root, cfg)
    print(f"  update  {cfg_path}")

    # Every property kind is purely additive to _core.h — no re-render, no
    # splice:
    #   field-backed  -> a new <obj>_state_t struct member (set via the setter,
    #                    so it needs no create/reset wiring; injected directly).
    #   computed      -> a getter/setter declaration the user implements in the
    #                    sacred _core.c.
    #   buf/expr      -> pure glue; their accessors are inlined into _ext.c, so
    #                    nothing is added to _core.h.
    #   container     -> the plain-C accessors (count, and key for a dict, and
    #                    value unless it returns a PyObject *). A PyObject *
    #                    value_fn needs Python.h and so is forward-declared in
    #                    the glue instead -- see _methods._container_getter.
    core_h = INC.core_h(root, object_name, cfg)
    if container:
        fns = CSYM.container_accessors(csym, prop_entry)
        state_t = f"const {csym}_state_t *"
        decls = [f"size_t {fns['count_fn']}({state_t}state);"]
        if ctype == "dict":
            decls.append(
                f"const char *{fns['key_fn']}({state_t}state, size_t i);"
            )
        if codec:
            # gh-554: a codec property decodes an entry_fn cursor. jm does NOT
            # declare entry_fn or its struct (the read mirror of the write
            # side's undeclared sink_fn) — the user declares both in _core.h (or
            # a `header` the property names), so jm injects only count_fn/key_fn.
            pass
        else:
            vtype = value_type or T.OBJECT_VALUE_TYPE
            if vtype != T.OBJECT_VALUE_TYPE:
                vdisp = vtype
                if not vdisp.endswith("*"):
                    vdisp += " "
                decls.append(
                    f"{vdisp}{fns['value_fn']}({state_t}state, size_t i);"
                )
        # Bodies first: a header-only component's body is a `static inline`
        # definition in the header, and the declaration pass below skips a
        # symbol the header already defines (gh-468) -- the other order
        # leaves a non-static prototype the definition cannot follow.
        scaffold_accessor_bodies(root, object_name, decls)
        if _inject_decls_into_core_h(
            core_h, object_name, decls, family=C.core_family(cfg, object_name)
        ):
            print(f"  update  {core_h}")
    elif field:
        disp = ctype
        if _inject_struct_field(core_h, object_name, f"{disp} {prop_name};"):
            print(f"  update  {core_h}")
    elif buf_field and getter_status:
        # gh-2543: the view reads the buffer member itself; what the author
        # implements is the status function the binding calls first.
        decls = buffer_status_decls(prop_entry, csym=csym)
        scaffold_accessor_bodies(root, object_name, decls)  # first; see above
        if _inject_decls_into_core_h(
            core_h, object_name, decls, family=C.core_family(cfg, object_name)
        ):
            print(f"  update  {core_h}")
    elif not buf_field and not expr and not capsule:
        decls = plain_accessor_decls(
            object_name,
            prop_name,
            ctype,
            writable,
            csym=csym,
            setter_type=setter_return_type(prop_entry),
            getter_status=getter_status,  # gh-2538
        )
        scaffold_accessor_bodies(root, object_name, decls)  # first; see above
        if _inject_decls_into_core_h(
            core_h, object_name, decls, family=C.core_family(cfg, object_name)
        ):
            print(f"  update  {core_h}")

    # Regenerate the glue (Python getset descriptor + binding).  Module objects
    # share one _ext.c (rebuilt by _regenerate_module); standalone objects own
    # their _ext.c. The assembly chain lives in _glue so `jm warning` and any
    # future manifest-driven command render from the identical context (gh-446
    # was a divergence between two copies of it).
    _glue.regenerate(root, cfg, object_name, module, pkg)

    print()
    rw = "read/write" if writable else "read-only"
    if container and codec:
        fns = CSYM.container_accessors(csym, prop_entry)
        e_fn = fns["entry_fn"]
        core_c = _body_file
        todo = [fns["count_fn"]]
        if ctype == "dict":
            todo.append(fns["key_fn"])
        todo.append(e_fn)
        print(
            f"Done!  Implement {', '.join(f'{n}()' for n in todo)} in"
            f" {core_c};\n"
            f"       jm generates the '{codec}' decode over {e_fn}()."
            f"  [{ctype}, {rw}]"
        )
    elif container:
        fns = CSYM.container_accessors(csym, prop_entry)
        todo = [fns["count_fn"]]
        if ctype == "dict":
            todo.append(fns["key_fn"])
        vtype = value_type or T.OBJECT_VALUE_TYPE
        core_c = _body_file
        if vtype == T.OBJECT_VALUE_TYPE:
            print(
                f"Done!  Implement {', '.join(f'{n}()' for n in todo)} in"
                f" {core_c},\n"
                f"       and {fns['value_fn']}() -- which returns a"
                f" PyObject * and so needs\n"
                f"       Python.h -- in a hand-written"
                f" {object_name}_ext_extra.c alongside the\n"
                f"       generated binding.  [{ctype}, {rw}]"
            )
        else:
            todo.append(fns["value_fn"])
            print(
                f"Done!  Implement {', '.join(f'{n}()' for n in todo)}\n"
                f"       in {core_c}  [{ctype}, {rw}]"
            )
    elif is_json:
        print(
            f"Done!  Implement {CSYM.property_getter(csym, prop_name)}() in"
            f" {_body_file}: return a malloc'd\n"
            f"       JSON document (the binding parses it and frees it), or"
            f" NULL to raise.  [json, read-only]"
        )
    elif field:
        print(
            f"Done!  Struct field '{prop_name}' added to"
            f" {csym}_state_t; getter/setter auto-implemented.  [{rw}]"
        )
    elif buf_field:
        # gh-2543: a view has no getter to implement -- the binding reads
        # the member -- so naming one sent the author to write dead code.
        # A status function, when declared, is named below.
        print(
            f"Done!  View over {csym}_state_t.{buf_field}"
            f" ({len_field} elements).  [{rw}]"
        )
    else:
        print(
            f"Done!  Implement {CSYM.property_getter(csym, prop_name)}() in"
            f" {_body_file}"
            f"  [{rw}]"
        )
    status_fn = CSYM.status_reader(csym, prop_entry)
    getter_raise = property_getter_raise(prop_entry, status_fn)
    if getter_raise is not None and buf_field:
        # gh-2543: the binding calls the status function before it builds
        # the view; it writes nothing.
        print(
            f"       Implement {status_fn}()\n"
            f"       in {_body_file}: non-zero means there is\n"
            f"       no view, and the read raises {getter_raise[0]}."
        )
    elif getter_raise is not None:
        # gh-2538: the binding tests the getter's status and reads the value
        # from the out-pointer, so the definition must take both.
        print(
            f"       {status_fn}() returns int"
            f" and writes the value to *out:\n"
            f"       non-zero means there is none, and the read raises"
            f" {getter_raise[0]}."
        )
    if error and writable:
        # gh-2182: the binding tests the setter's return, so it must be an
        # int -- jm declares it so where it declares the setter at all, and
        # an author-declared one (an `expr` property's) must say so too.
        print(
            f"       {CSYM.property_setter(csym, prop_name)}() returns int:"
            f" non-zero refuses the value\n"
            f"       and the assignment raises {error}."
        )
