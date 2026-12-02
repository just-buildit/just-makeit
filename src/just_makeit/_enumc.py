"""_enumc.py — one emitter for "validate a choice string to its enum int".

gh-1026. The issue counted **four** places re-spelling the same C. Scanning
for the shape rather than trusting the list found **ten**, which is the usual
result and the reason the gate scans:

| site                                    | symbols                       |
| --------------------------------------- | ----------------------------- |
| module-function param                   | bare                          |
| handle create-arg                       | bare                          |
| handle method arg / factory param       | bare (gh-2228)                |
| composer serializer param               | bare                          |
| composer source `tp_init` field         | bare                          |
| composer source property setter         | bare                          |
| composer segment property setter        | bare                          |
| composer decoded-getter / from-dict     | bare                          |
| object property setter                  | ``_enum_index_<Component>``   |
| object method param                     | ``_enum_index_<Component>``   |
| composer C CLI flag (gh-2140)           | bare                          |
| (+ the shared lookup body, already one) | —                             |

The lookup *body* was already shared — three of them imported one constant —
but the **tables** and the **call sites** were not, which is the half that
actually drifted. gh-1021 gave method parameters the property path's message:

    ValueError: invalid kind 'nope' (choices: none, rs, conv)

while the module-function path — the same feature on a different surface —
still said only ``invalid sample_type 'nope'``. One manifest, two wordings of
one refusal, decided by whether the enum was declared on a function or on a
method. That is a user-visible inconsistency created by the duplication, not
by anyone's decision.

So this file owns three things and every face calls it:

* :func:`render_tables` — the lookup, and the "order is the C int" contract;
* :func:`symbols` — how the pair is named in a given namespace;
* :func:`render_tables` / :func:`validate_c` — the tables and the call site.

**On the namespace.** A module's ``_ext.c`` ``#include``s every object's
fragment into one translation unit, and a view (gh-504) adds another type over
the same component, so two types there may reference the same ``[[enum]]``.
An empty *prefix* is the module-wide pair (functions, handles, composers);
a type name is that type's own. One parameter, both conventions, and no third
one can appear by accident.

gh-2948: **no two derived names can be equal, whatever an enum or a class is
called**. An enum named ``index`` made its table ``_enum_index``, the lookup's
own name. The names are disjoint by construction, not by a list of refused
words. Write ``<key>`` for ``<name>`` (module-wide) or
``<len(Class)>_<Class>_<name>`` (a type's own):

==================== =========================================
``_enum_<key>``      the choice strings
``_enumval_<key>``   their C constants (``enumerators`` only)
``_enumstr_<key>``   the reverse lookup (``enumerators`` only)
``_enumfind``        the module-wide choice lookup
``_enumfind_<C>``    class ``C``'s choice lookup
==================== =========================================

The four families differ before any manifest name begins, so a name of one is
never a name of another. Within a family, an enum name cannot start with a
digit (`_config.require_declared_names` holds every declared name to an
identifier), so a module-wide key never reads as a type's; and
the length says where ``Class`` ends, so ``(A, b_c)`` and ``(A_b, c)`` stay
two names. A table keeps the ``_enum_`` start and the enum's name at its end.

A module object's tables live in its kept fragment, so the older spellings
are renamed there (:func:`migrate`); :func:`old_name` is the one statement of
what each name used to be.

**The fifth spelling is deliberately not here.** An ``init_param``'s
``type = "enum:<name>"`` flattens through ``C.resolve_enum_type`` to
``string_enum:a,b,c`` and emits an inline ``strcmp`` if/else chain in
``_context/_state`` — no table, no lookup, and by then the enum's *name* is
gone, so it cannot name the choices even if it wanted to. Folding it in means
either teaching ``init_params`` the ``enum`` key or unflattening a type string
after the fact; both are a feature, not a de-duplication, and doing one of them
inside this change would hide it. It is filed separately.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from pathlib import Path

from . import _incpath as INC
from ._docstring import summary_docstring
from . import _links as LK

#: The shared string-enum → index lookup, as C.
#:
#: Order **is** the C int — the ``[[enum]]`` SSOT contract, which is why that
#: list is append-only — unless the enum declares ``enumerators``: then the
#: lookup's result is an index into a table of those constants (gh-1450). Every face indexes the same tables the same way, so a
#: value's integer meaning cannot differ between a property, a method
#: parameter, a module function and a handle constructor.
_INDEX_FN_TEMPLATE = "\n".join(
    [
        "/* String-enum tables — order is the C int (the [[enum]] SSOT). */",
        "static int",
        "{fn}(const char *const *tab, const char *s)",
        "{{",
        "    for (int i = 0; tab[i]; i++)",
        "        if (strcmp(tab[i], s) == 0)",
        "            return i;",
        "    return -1;",
        "}}",
        "",
    ]
)

#: The four families of file-scope names, each spelled before any manifest
#: name begins (gh-2948; the module docstring's table).
_TABLE = "_enum_"
_VALUES = "_enumval_"
_REVERSE = "_enumstr_"
_FIND = "_enumfind"

#: A type's own key: ``<len>_<Class>_<name>``.
_SCOPED_KEY = re.compile(r"(\d+)_(\w+)")


def _key(prefix: str, name: str) -> str:
    return f"{len(prefix)}_{prefix}_{name}" if prefix else name


def symbols(prefix: str, name: str) -> tuple[str, str]:
    """``(index_fn, table)`` for one enum in the *prefix* namespace.

    An empty *prefix* is the module-wide convention that module functions,
    handles and composers all use; a type name is the object-scoped one
    gh-519 introduced for properties and gh-1021 extended to method
    parameters.

    Examples
    --------
    >>> symbols("", "kind")
    ('_enumfind', '_enum_kind')
    >>> symbols("Acq", "kind")
    ('_enumfind_Acq', '_enum_3_Acq_kind')

    An enum may be named for anything jm declares (gh-2948):

    >>> symbols("", "index")
    ('_enumfind', '_enum_index')
    """
    find = f"{_FIND}_{prefix}" if prefix else _FIND
    return (find, _TABLE + _key(prefix, name))


def values_name(prefix: str, name: str) -> str:
    """The array of C constants an ``enumerators`` enum's choices bind to.

    >>> values_name("", "kind"), values_name("Acq", "kind")
    ('_enumval_kind', '_enumval_3_Acq_kind')
    """
    return _VALUES + _key(prefix, name)


def reverse_name(prefix: str, name: str) -> str:
    """The function answering an ``enumerators`` constant's choice string.

    >>> reverse_name("", "kind"), reverse_name("Acq", "kind")
    ('_enumstr_kind', '_enumstr_3_Acq_kind')
    """
    return _REVERSE + _key(prefix, name)


def family(table: str) -> "tuple[str, str]":
    """``(values, reverse)``: the other names declared for *table*'s enum.

    >>> family(symbols("Acq", "k")[1])
    ('_enumval_3_Acq_k', '_enumstr_3_Acq_k')
    >>> family(symbols("", "index")[1])
    ('_enumval_index', '_enumstr_index')
    """
    key = table[len(_TABLE) :]
    return (_VALUES + key, _REVERSE + key)


#: A use of one enum's table, constants or reverse lookup; group 1 its key.
_MEMBER = re.compile(r"\b(?:_enum_|_enumval_|_enumstr_)(\w+)")


def tables_used(code: str, declared: "Iterable[str]") -> "set[str]":
    """The tables among *declared* whose family *code* names. The lookups
    are not a member of any: they search whatever table they are handed.

    *declared* is the tables jm declares for the file (:func:`jm_tables`):
    an author's own identifier may start the same way.

    >>> code = "_enumstr_k(v); _enumfind_A(_enum_1_A_j, s); _enum_mine"
    >>> sorted(tables_used(code, {"_enum_k", "_enum_1_A_j"}))
    ['_enum_1_A_j', '_enum_k']
    """
    named = {_TABLE + m.group(1) for m in _MEMBER.finditer(code)}
    return named & set(declared)


def jm_tables(existing: "Iterable[str]", rendered: "Iterable[str]") -> "set":
    """The enum tables jm declares for a kept file: every one the render
    declares, and each class table the file still has from an earlier one.

    >>> sorted(jm_tables(["_enum_1_A_j", "_enum_mine"], ["_enum_1_A_k"]))
    ['_enum_1_A_j', '_enum_1_A_k']
    """
    return {n for n in rendered if n.startswith(_TABLE)} | {
        n for n in existing if n.startswith(_TABLE) and old_name(n) is not None
    }


def _old_key(key: str) -> str:
    m = _SCOPED_KEY.fullmatch(key)
    if not m:
        return key
    n, rest = int(m.group(1)), m.group(2)
    return f"{rest[:n]}_{rest[n + 1 :]}"


def old_name(new: str) -> "str | None":
    """What jm spelled the name *new* before gh-2948, or ``None``.

    ``None`` for a module-wide table, whose name is unchanged, and for
    anything that is not one of the four families.

    >>> [old_name(n) for n in ("_enumfind", "_enumfind_Acq")]
    ['_enum_index', '_enum_index_Acq']
    >>> [old_name(n) for n in ("_enum_3_Acq_k", "_enumval_3_Acq_k")]
    ['_enum_Acq_k', '_enum_Acq_k_c']
    >>> old_name("_enumstr_k"), old_name("_enum_k"), old_name("other")
    ('_enum_k_name', None, None)
    """
    if new == _FIND or new.startswith(f"{_FIND}_"):
        return "_enum_index" + new[len(_FIND) :]
    for family, suffix in ((_VALUES, "_c"), (_REVERSE, "_name")):
        if new.startswith(family):
            return f"{_TABLE}{_old_key(new[len(family) :])}{suffix}"
    if new.startswith(_TABLE) and _SCOPED_KEY.fullmatch(new[len(_TABLE) :]):
        return _TABLE + _old_key(new[len(_TABLE) :])
    return None


#: Any name of the four families, as it appears in generated C.
_ANY_NAME = re.compile(r"\b_enum(?:_|val_|str_|find)\w*")


def renames(rendered: str) -> "tuple[dict[str, str], set[str]]":
    """``(old -> new, tables)`` for the enum names *rendered* C spells.

    gh-2948. Read off a fresh render, never off a list of the manifest's
    enums: what a kept file must follow is exactly what jm writes now.
    *tables* is every ``_enum_`` name in the render, each of which is a
    current name even where it reads like an old one (``_enum_index`` is the
    table of an enum called ``index``).

    >>> r, tables = renames("_enumfind_Acq(_enum_3_Acq_k, s); _enum_index[0]")
    >>> r == {"_enum_Acq_k": "_enum_3_Acq_k",
    ...       "_enum_index_Acq": "_enumfind_Acq"}
    True
    >>> sorted(tables)
    ['_enum_3_Acq_k', '_enum_index']
    """
    # Imported here: `_docsync` imports `_render`, which imports this
    # module.
    from ._docsync import _code_mask

    # Code only: a comment mentioning an older name does not make it one
    # jm still writes.
    found = set(_ANY_NAME.findall(_code_mask(rendered)))
    out: "dict[str, str]" = {}
    # Tables first: where two old spellings coincide, the old C did not
    # compile, and the table is the one other C names.
    for new in sorted(found, key=lambda n: (not n.startswith(_TABLE), n)):
        old = old_name(new)
        if old is not None:
            out.setdefault(old, new)
    return out, {n for n in found if n.startswith(_TABLE)}


def _spelled(mask: str, old: "Iterable[str]") -> "list[re.Match]":
    """Every whole-identifier use of a name in *old* in code *mask*."""
    names = sorted(old)
    if not names:
        return []
    alt = "|".join(map(re.escape, names))
    return list(re.finditer(rf"\b(?:{alt})\b", mask))


def migrate(text: str, rendered: str) -> "tuple[str, list[tuple[str, str]]]":
    """*text*, a kept C file, with its older enum names renamed.

    gh-2948. A module object's fragment is the author's file, and it both
    defines its tables and calls them from bodies jm never re-renders, so
    every spelling moves together. Code only: a comment or a string is left
    as written. A name the file itself defines is its own, so it is renamed
    even where the render has a module-wide table spelled the same.

    Parameters
    ----------
    text : str
        The kept file.
    rendered : str
        The C jm renders for the same translation unit now.

    Returns
    -------
    tuple
        ``(text, [(old, new), ...])``, the renames that applied.

    >>> kept = 'static const char *const _enum_A_k[] = {"x"}; /* _enum_A_k */'
    >>> out, done = migrate(kept, "_enum_1_A_k")
    >>> out
    'static const char *const _enum_1_A_k[] = {"x"}; /* _enum_A_k */'
    >>> done
    [('_enum_A_k', '_enum_1_A_k')]
    >>> migrate(out, "_enum_1_A_k") == (out, [])
    True
    """
    # Imported here: `_docsync` imports `_render`, which imports this module.
    from ._docsync import _code_mask, _file_scope_decls

    new_of, tables = renames(rendered)
    defined = set(_file_scope_decls(text))
    todo = [o for o in new_of if o in defined or o not in tables]
    done: "set[str]" = set()
    for m in reversed(_spelled(_code_mask(text), todo)):
        old = m.group(0)
        done.add(old)
        text = text[: m.start()] + new_of[old] + text[m.end() :]
    return text, [(o, new_of[o]) for o in sorted(done)]


def hook_errors(
    root: Path, cfg: dict, directory: Path, rendered: str
) -> "list[str]":
    """Why the hand-written hooks of *directory* no longer compile (gh-2948).

    jm never writes a ``*_extra.c`` / ``*_prologue.c``, and the binding
    ``#include``s them beside its enum names, so one spelling an older name
    is refused naming the new one, rather than left for the compiler.

    Parameters
    ----------
    root : Path
        The project.
    cfg : dict
        Its manifest. A name defined by a file jm may not write
        (``status_allow``) is still there, so a hook may spell it.
    directory : Path
        The translation unit's source directory in it.
    rendered : str
        The C jm renders for that translation unit now.

    Returns
    -------
    list of str
        One sentence per hook file that spells an older name.
    """
    from . import _config as C
    from . import _links as LK
    from ._docsync import _code_mask, _file_scope_decls
    from ._extrahook import HOOK_SUFFIXES

    new_of, tables = renames(rendered)
    if not new_of or not LK.is_dir(
        directory,
        LK.absent("whether a path hook_errors writes or reads is there"),
    ):
        return []
    texts: "dict[Path, str]" = {}
    # A name a hook, or a file jm may not write, defines stays defined.
    theirs: "set[str]" = set()
    for p in LK.files(
        directory,
        "*.c",
        why=LK.check("the enum tables the author's C defines"),
    ):
        hook = p.name.endswith(HOOK_SUFFIXES)
        if not hook and C.may_write_module_file(cfg, None, root, p):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        theirs |= set(_file_scope_decls(text))
        if hook:
            texts[p] = text
    todo = [o for o in new_of if o not in theirs and o not in tables]
    errors = []
    for path, text in texts.items():
        found = sorted({m.group(0) for m in _spelled(_code_mask(text), todo)})
        if found:
            errors.append(
                f"{path.relative_to(root).as_posix()} spells "
                + ", ".join(f"`{o}` (now `{new_of[o]}`)" for o in found)
                + " -- jm renamed its generated enum names (gh-2948) and"
                " never edits this file, so respell each yourself"
            )
    return errors


def _extensions(cfg: dict) -> "Iterable[tuple[str, list[tuple]]]":
    """``(label, types)`` for each extension that publishes enums: a
    module's objects and the views it registers, and each standalone object.
    *types* are the arguments `_context.enum_publication` takes."""
    from . import _config as C
    from ._stubs import view_overlay

    def one(owner: dict, name: str, cls: str) -> tuple:
        return (name, cls, C.methods(owner, name), C.properties(owner, name))

    grouped: "set[str]" = set()
    for module in C.modules(cfg):
        objects = C.module_objects(cfg, module)
        grouped.update(objects)
        types = [one(cfg, o, C.resolved_class_name(cfg, o)) for o in objects]
        for parent, view in C.module_views(cfg, module):
            synth, overlay = view_overlay(cfg, parent, view)
            types.append(one(overlay, synth, view["class_name"]))
        yield f"module `{module}`", types
    for obj in C.components(cfg):
        if obj not in grouped and isinstance(cfg.get(obj), dict):
            cls = C.resolved_class_name(cfg, obj)
            yield f"object `{obj}`", [one(cfg, obj, cls)]


def attribute_errors(cfg: dict) -> "list[str]":
    """Each published attribute two ``[[enum]]`` rows would both be.

    gh-2948. An extension publishes each enum its types index under the name
    upper-cased (:func:`py_name`), once: of ``kind`` and ``Kind`` in one
    extension, the first was published and the other's choices silently
    dropped. In two extensions they are two attributes, so only one that
    would hold both is refused. So too for one name declared twice with
    different choices, of which only one row is read: refused where an
    extension publishes it. A row repeated word for word loses nothing.

    The extensions' enums are asked of `_context.enum_publication`, which
    the stub is written from.

    >>> two = {"enum": [{"name": "kind", "values": ["a"]},
    ...                 {"name": "Kind", "values": ["b"]}]}
    >>> prop = lambda e: {"properties": [
    ...     {"name": "p", "type": "int", "enum": e}]}
    >>> attribute_errors({**two, "one": prop("kind"), "two": prop("Kind")})
    []
    >>> both = {"properties": prop("kind")["properties"] + [
    ...     {"name": "q", "type": "int", "enum": "Kind"}]}
    >>> print(attribute_errors({**two, "one": both})[0].split(" -- ")[0])
    object `one` publishes [[enum]] 'kind' and [[enum]] 'Kind' as one \
attribute `KIND`
    >>> twice = {"enum": two["enum"][:1] * 2, "one": prop("kind")}
    >>> attribute_errors(twice)
    []
    >>> twice["enum"] = [two["enum"][0], {"name": "kind", "values": ["z"]}]
    >>> print(attribute_errors(twice)[0].split(" -- ")[0])
    object `one` publishes [[enum]] 'kind', declared twice with different \
choices
    """
    from . import _config as C

    rows: "dict[str, set]" = {}
    for e in cfg.get("enum", []):
        if e.get("name"):
            rows.setdefault(str(e["name"]), set()).add(
                (
                    tuple(e.get("values", [])),
                    tuple(e.get("enumerators") or ()),
                )
            )
    differing = {n for n, said in rows.items() if len(said) > 1}
    if not differing and len({py_name(n) for n in rows}) == len(rows):
        return []
    # Imported here: `_context` imports this module.
    from ._context._methods import enum_publication

    enums = C.enums(cfg)
    errors: "list[str]" = []
    for label, types in _extensions(cfg):
        first: "dict[str, str]" = {}
        for name, cls, methods, properties in types:
            try:
                entries = enum_publication(
                    name, cls, methods, properties, enums
                )
            except ValueError:
                # An unknown enum, or a row the render refuses by itself.
                continue
            for entry in entries:
                if entry["enum"] in differing:
                    errors.append(
                        f"{label} publishes [[enum]] '{entry['enum']}',"
                        " declared twice with different choices -- only one"
                        " row is read, so remove the other."
                    )
                other = first.setdefault(entry["py"], entry["enum"])
                if other != entry["enum"]:
                    errors.append(
                        f"{label} publishes [[enum]] '{other}' and [[enum]]"
                        f" '{entry['enum']}' as one attribute `{entry['py']}`"
                        " -- an enum is published under its name in upper"
                        " case, so rename one."
                    )
    return list(dict.fromkeys(errors))


def render_tables(
    used: list[str],
    enums: dict[str, list[str]],
    *,
    prefix: str = "",
    include_string_h: bool = False,
    looked_up: "list[str] | None" = None,
    decoded: "list[str] | None" = None,
) -> str:
    """The lookup plus one ``static const char *const`` table per enum.

    Parameters
    ----------
    used : list of str
        Enum names, in first-reference order. Each face decides its own set —
        a handle scans its create-args and getters, a composer its source and
        segment tables, a module its functions — and only the *set* differs,
        which is why that is the parameter rather than the manifest.
    looked_up : list of str, optional
        The enums whose choice STRING some generated call site turns into
        its int -- the ones a :func:`validate_c` block is emitted for. The
        lookup is emitted only when this is non-empty (gh-1745): a face that
        only decodes (a read-only property, a handle getter) indexes the
        table but never calls the lookup, and an uncalled ``static``
        function is ``-Wunused-function``, an error under ``-Werror``. A
        face passes the set its call sites are emitted from, through the
        same predicate, so the two cannot disagree. ``None`` means every
        enum in *used* is looked up -- true of each face that does not pass
        it, whose every reference is a parameter or a setter.
    decoded : list of str, optional
        The enums whose C int some generated call site turns back into its
        choice string -- through :func:`decode_c` or :func:`name_expr`. The
        mirror of *looked_up* (gh-1748): an enum that declares
        ``enumerators`` gets a :func:`reverse_name` lookup, and only
        those two emitters call it, so it is emitted only for an enum in
        this set. A face that only looks an enum up (a module function
        parameter, a handle create-arg, a composer CLI flag) would
        otherwise carry a function nothing calls, which clang reports as
        ``-Wunused-function`` in a main file. ``None`` means every enum in
        *used* is decoded.
    enums : dict
        The ``[[enum]]`` registry: name → ordered choices.
    prefix : str, optional
        Symbol namespace; see :func:`symbols`.
    include_string_h : bool, optional
        Emit an explicit ``#include <string.h>`` above the block. True for the
        object-scoped fragment, which is spliced into a file that may not have
        pulled it in; ``Python.h`` already does, but the block then stands on
        its own wherever it lands.

    Returns
    -------
    str
        C source. An empty *used* with no *looked_up* still emits the lookup,
        matching what every face did before this was shared — a caller that
        wants nothing emitted for an enum-free component checks that before
        calling.

    Examples
    --------
    A decode-only face gets the table and no lookup:

    >>> "_enumfind" in render_tables(["k"], {"k": ["a"]}, looked_up=[])
    False
    >>> "_enumfind" in render_tables(["k"], {"k": ["a"]}, looked_up=["k"])
    True

    and a lookup-only face gets no reverse lookup for a constant-bound enum:

    >>> from just_makeit._config import EnumChoices
    >>> reg = {"k": EnumChoices(["a"], constants=["K_A"])}
    >>> "_enumstr_k" in render_tables(["k"], reg, decoded=[])
    False
    >>> "_enumstr_k" in render_tables(["k"], reg, decoded=["k"])
    True
    """
    index_fn, _ = symbols(prefix, "")
    parts: list[str] = []
    if looked_up is not None and not looked_up:
        # gh-1745: no call site, so no lookup -- and no <string.h> for it.
        include_string_h = False
    if include_string_h:
        parts += [
            "/* gh-519: strcmp for the enum lookup below. Python.h already",
            " * pulls in <string.h>, but the include is explicit so the block",
            " * stands on its own wherever it is spliced. */",
            "#include <string.h>",
            "",
        ]
    if looked_up is None or looked_up:
        parts.append(_INDEX_FN_TEMPLATE.format(fn=index_fn))
    else:
        # The comment the lookup carries heads the tables either way.
        parts.append(_INDEX_FN_TEMPLATE.splitlines()[0])
    for name in used:
        _, table = symbols(prefix, name)
        items = "".join(f'    "{v}",\n' for v in enums.get(name, []))
        parts.append(f"static const char *const {table}[] = {{")
        parts.append(items + "    NULL,")
        parts.append("};")
        consts = constants_of(enums, name)
        if consts:
            # gh-1450: the C value of each choice, by NAME -- the compiler
            # checks every one, so a renamed constant fails the build rather
            # than shifting what a string means -- and the reverse lookup,
            # as a function so it can stand where an expression must.
            values = values_name(prefix, name)
            parts.append(f"static const int {values}[] = {{")
            parts.append("".join(f"    {c},\n" for c in consts) + "};")
        if consts and (decoded is None or name in decoded):
            # gh-1748: only where a decode_c / name_expr call site exists.
            # `static inline` alone did not make an uncalled one quiet:
            # clang reports an unused `static inline` defined in the main
            # file, which every face's TU is.
            parts += [
                "static inline const char *",
                f"{reverse_name(prefix, name)}(long v)",
                "{",
                f"    for (int j = 0; j < {len(consts)}; j++)",
                f"        if ({values_name(prefix, name)}[j] == v)",
                f"            return {table}[j];",
                "    return NULL;",
                "}",
            ]
        parts.append("")
    return "\n".join(parts)


def constants_of(
    enums: "dict[str, list[str]] | None", name: str
) -> "list[str] | None":
    """The C constant each of *name*'s choices binds to, or ``None``.

    Read off the registry (`_config.EnumChoices`), which every face already
    takes -- so no face can emit an enum without its constants. ``None``
    means position is the C int, the contract before gh-1450.
    """
    return getattr((enums or {}).get(name), "constants", None)


def table_names(
    used: "list[str]",
    enums: "dict[str, list[str]]",
    *,
    decoded: "list[str] | None" = None,
    prefix: str = "",
) -> "list[tuple[str, str]]":
    """``(enum, C name)`` for each file-scope name :func:`render_tables`
    defines for the enums in *used*: the table, and for a constant-bound
    enum its values and, where decoded, its reverse lookup.

    gh-2926: what a kind's member table lists, so a name it derives from an
    enum is one it declares. The arguments are :func:`render_tables`'s own.

    >>> from just_makeit._config import EnumChoices
    >>> reg = {"k": EnumChoices(["a"], constants=["K_A"]), "j": ["b"]}
    >>> [n for _, n in table_names(["k", "j"], reg)]
    ['_enum_k', '_enumval_k', '_enumstr_k', '_enum_j']
    >>> [n for _, n in table_names(["k"], reg, decoded=[])]
    ['_enum_k', '_enumval_k']
    """
    out: "list[tuple[str, str]]" = []
    for name in used:
        _, table = symbols(prefix, name)
        out.append((name, table))
        if constants_of(enums, name):
            out.append((name, values_name(prefix, name)))
            if decoded is None or name in decoded:
                out.append((name, reverse_name(prefix, name)))
    return out


def py_name(ename: str) -> str:
    """The module attribute an ``[[enum]]``'s choices are published under.

    gh-2344. The enum's ``name`` in upper case, as a module constant:
    ``async_dsss_rx_state`` becomes ``ASYNC_DSSS_RX_STATE``, so a status
    field's integer is decoded as ``ASYNC_DSSS_RX_STATE[v]``. Upper-casing
    is the whole rule. No helper in ``_csym`` fits: its ``upper`` takes an
    owning component, and an enum is not one.

    >>> py_name("async_dsss_rx_state")
    'ASYNC_DSSS_RX_STATE'
    """
    return ename.upper()


def _is_dense(consts: "list[str] | None", n: int) -> bool:
    """Whether a choice's position is its C value, so a tuple can index it.

    Without ``enumerators`` position is the C int by contract. With them,
    jm cannot read the constants' values (they are C names), so only the
    literal spelling ``0, 1, ..., n-1`` proves position and value agree.
    Anything else -- a name, a hex literal, a gap -- is a dict, which is
    always right.

    >>> _is_dense(None, 2), _is_dense(["0", "1"], 2), _is_dense(["A", "B"], 2)
    (True, True, False)
    """
    if consts is None:
        return True
    return len(consts) == n and all(c == str(i) for i, c in enumerate(consts))


def publication(
    used: list[str],
    enums: "dict[str, list[str]] | None",
    *,
    prefix: str = "",
) -> list[dict]:
    """One entry per enum in *used*: what its Python-visible value is.

    gh-2344. The single description of an enum's Python face. The C side
    (:func:`publish_c`) and the stub (:func:`publish_pyi`) both read these
    entries, and the table each one names is the one :func:`render_tables`
    emits from the same *used* list, so the published value and the binding's
    private table cannot describe two different lists.

    Each entry is a dict with keys ``enum`` (the ``[[enum]]`` name), ``py``
    (the module attribute, :func:`py_name`), ``table`` (the C array of
    choice strings, :func:`symbols`), ``count`` (its length), ``dense`` (a
    tuple, else a dict keyed by ``consts``), ``consts`` (the C constant
    array's name, or ``None`` when the enum has none) and ``doc`` (the
    attribute's docstring, :func:`doc_of`).

    >>> e = publication(["k"], {"k": ["a", "b"]}, prefix="Acq")[0]
    >>> e["py"], e["table"], e["dense"], e["consts"]
    ('K', '_enum_3_Acq_k', True, None)
    """
    out: list[dict] = []
    for name in used:
        choices = list((enums or {}).get(name, []))
        consts = constants_of(enums, name)
        _, table = symbols(prefix, name)
        dense = _is_dense(consts, len(choices))
        out.append(
            {
                "enum": name,
                "py": py_name(name),
                "table": table,
                "count": len(choices),
                "dense": dense,
                "consts": values_name(prefix, name) if consts else None,
                "doc": doc_of(enums, name, dense),
            }
        )
    return out


def doc_of(
    enums: "dict[str, list[str]] | None", name: str, dense: bool
) -> str:
    """The docstring of the attribute enum *name* is published under.

    gh-2606. The ``[[enum]]`` row's ``doc`` key when it declares one, read
    off the registry (``_config.EnumChoices.doc``) as ``constants`` is.
    Otherwise a generated sentence, so a published table is never
    undocumented: a documentation tool such as mkdocstrings hides an
    attribute that has no docstring.

    The sentence is for the reader of an API reference, so it carries no
    manifest syntax: it names the enum, says how the value is looked up --
    by position for a tuple, by code for a dict -- and for a dict names
    the first and last C constants, the codes a C reader knows.

    >>> from just_makeit._config import EnumChoices as E
    >>> doc_of({"k": E(["a"], doc="Mode code to name.")}, "k", True)
    'Mode code to name.'
    >>> print(doc_of({"k": E(["a", "b"])}, "k", True))
    Names of the k values, indexed by value.
    >>> print(doc_of({"k": E(["a", "b"], ["K_A", "K_B"])}, "k", False))
    Names of the k values, keyed by code (K_A .. K_B).
    """
    declared = str(getattr((enums or {}).get(name), "doc", "") or "")
    if declared.strip():
        return declared.strip()
    head = f"Names of the {name} values, "
    if dense:
        return head + "indexed by value."
    # Not dense means the enum declares `enumerators` (`_is_dense`), so
    # there is a first and a last constant to name.
    consts = constants_of(enums, name) or [""]
    span = consts[0] if len(consts) == 1 else f"{consts[0]} .. {consts[-1]}"
    return head + f"keyed by code ({span})."


def _defines(mask: str, name: str) -> bool:
    """Whether code *mask* (comments and literals blanked) defines array
    *name*: ``name[] =``, the shape :func:`render_tables` writes."""
    return re.search(rf"\b{re.escape(name)}\s*\[\s*\]\s*=", mask) is not None


def fragment_publication(
    root: "Path | None",
    cname: str,
    obj: str,
    entries: "list[dict]",
    writable: "Callable[[Path, Path], bool] | None" = None,
) -> list[dict]:
    """The *entries* module object *obj*'s fragment can publish.

    gh-2344. A module object's tables live in its fragment,
    ``native/src/<cname>/<cname>_ext_<obj>.c``, which is sacred: ``apply``
    only appends members it lacks, so an ``enum =`` declared on a param the
    fragment already binds never brings its table. The aggregator, which
    is regenerated from the manifest, would then publish a table nothing
    defines -- a C error, not a stale value. So what is published is read
    off the fragment itself: an entry is kept only when the fragment
    defines its table (and, for a constant-bound enum, its constants).

    The fragment read is the real project's, also under ``apply``'s temp
    replay (``_init._real_root``). A fragment not yet on disk keeps every
    entry: the render that writes it emits every table the manifest uses. With no *root* there is no
    fragment to read, and the manifest's answer stands. The aggregator and
    the module stub both call this, so the ``.pyi`` declares exactly what
    the extension adds.

    A fragment may still spell a table as jm did before gh-2948
    (:func:`old_name`). It counts, under the new name, which :func:`migrate`
    gives it in the same run -- unless *writable* says jm may not write this
    fragment, when the entry keeps the name the fragment really has.

    >>> import tempfile
    >>> e = publication(["k"], {"k": ["a"]}, prefix="G")
    >>> d = Path(tempfile.mkdtemp())
    >>> [x["py"] for x in fragment_publication(d, "m", "g", e)]
    ['K']
    >>> f = d / "native" / "src" / "m" / "m_ext_g.c"
    >>> f.parent.mkdir(parents=True)
    >>> _ = f.write_text('/* _enum_1_G_k[] = */ static int y = 0;\\n')
    >>> fragment_publication(d, "m", "g", e)
    []
    >>> _ = f.write_text('static const char *const _enum_1_G_k[] = {1};\\n')
    >>> [x["py"] for x in fragment_publication(d, "m", "g", e)]
    ['K']
    >>> _ = f.write_text('static const char *const _enum_G_k[] = {"a"};\\n')
    >>> [x["table"] for x in fragment_publication(d, "m", "g", e)]
    ['_enum_1_G_k']
    >>> [x["table"] for x in fragment_publication(
    ...     d, "m", "g", e, writable=lambda root, path: False)]
    ['_enum_G_k']
    """
    if root is None or not entries:
        return entries
    # Imported here: `_object`, `_docsync` and `_init` import `_render`,
    # which imports this module.
    from . import _object
    from ._docsync import _code_mask
    from ._init import _real_root

    # `apply` renders into a temp replay whose fragments are fresh and hold
    # every table; the sacred fragment that will be compiled is the real
    # project's, as for the `_core.h` Doxygen -- and under `status`, the
    # user's rather than its scratch copy's.
    real = Path(_object._FRAGMENT_ROOT_OVERRIDE or _real_root(Path(root)))
    frag = INC.src_path(real, cname) / INC.fragment_name(cname, obj)
    if not LK.is_file(
        frag,
        LK.check("whether a path fragment_publication asks about is there"),
    ):
        return entries

    mask = _code_mask(frag.read_text(encoding="utf-8"))
    keeps = writable is not None and not writable(real, frag)
    out: "list[dict]" = []
    for e in entries:
        found = dict(e)
        for slot in ("table", "consts"):
            new = e[slot]
            if new is None or _defines(mask, new):
                continue
            old = old_name(new)
            if old is None or not _defines(mask, old):
                break
            if keeps:
                found[slot] = old
        else:
            out.append(found)
    return out


def module_publication(per_object: "Iterable[list[dict]]") -> list[dict]:
    """One entry per Python name across a module's objects.

    gh-2344. Two objects that index the same ``[[enum]]`` each carry its
    table, but the module has one attribute of that name: the first object
    to name it publishes it, and a second would only overwrite it. The
    aggregator, the module stub and the package ``__init__.py`` (gh-2372)
    all read the module's enums through this, so the extension, the
    ``.pyi`` and the re-export name the same list. *per_object* is each
    object's entries, already through :func:`fragment_publication`.

    >>> a = publication(["k"], {"k": ["x"]}, prefix="A")
    >>> b = publication(["k", "m"], {"k": ["x"], "m": ["y"]}, prefix="B")
    >>> [(e["py"], e["table"]) for e in module_publication([a, b])]
    [('K', '_enum_1_A_k'), ('M', '_enum_1_B_m')]
    """
    out: list[dict] = []
    seen: set[str] = set()
    for entries in per_object:
        for e in entries:
            if e["py"] not in seen:
                seen.add(e["py"])
                out.append(e)
    return out


def publish_c(entries: "list[dict]") -> str:
    """C statements that add each enum's value to the module being built.

    gh-2344. Each statement runs inside a ``PyInit_`` after ``m`` exists and
    reads the same choice array the binding indexes, so the Python value is
    built from the list the C int is decoded through, never from a second
    copy. A dense enum becomes a tuple, a constant-bound one a dict from the
    C constant to its name. The C is written in ``PyInit_``'s own style: a
    failed add releases the value and the module and returns ``NULL``.

    Returns ``""`` for no entries, so an enum-free module renders
    byte-identically to before.

    Examples
    --------
    >>> e = publication(["k"], {"k": ["a", "b"]}, prefix="A")
    >>> "PyTuple_New(2)" in publish_c(e)
    True
    >>> publish_c([])
    ''
    """
    parts: list[str] = []
    for e in entries:
        n, table, py = e["count"], e["table"], e["py"]
        if e["dense"]:
            body = [
                f"        PyObject *_e = PyTuple_New({n});",
                f"        for (Py_ssize_t _i = 0; _e && _i < {n}; _i++) {{",
                f"            PyObject *_s = PyUnicode_FromString({table}[_i]);",
                "            if (_s)",
                "                PyTuple_SET_ITEM(_e, _i, _s);",
                "            else",
                "                Py_CLEAR(_e);",
                "        }",
            ]
        else:
            body = [
                "        PyObject *_e = PyDict_New();",
                f"        for (Py_ssize_t _i = 0; _e && _i < {n}; _i++) {{",
                f"            PyObject *_k = PyLong_FromLong({e['consts']}[_i]);",
                f"            PyObject *_v = PyUnicode_FromString({table}[_i]);",
                "            if (!_k || !_v || PyDict_SetItem(_e, _k, _v) < 0)",
                "                Py_CLEAR(_e);",
                "            Py_XDECREF(_k);",
                "            Py_XDECREF(_v);",
                "        }",
            ]
        parts += [
            "    {  /* gh-2344: [[enum]] %s -> %s */" % (e["enum"], py),
            *body,
            f'        if (!_e || PyModule_AddObject(m, "{py}", _e) < 0) {{',
            "            Py_XDECREF(_e);",
            "            Py_DECREF(m);",
            "            return NULL;",
            "        }",
            "    }",
        ]
    return "\n".join(parts) + "\n" if parts else ""


def publish_pyi(entries: "list[dict]") -> str:
    """The ``.pyi`` declarations for the values :func:`publish_c` adds.

    A dense enum is ``tuple[str, ...]`` and a constant-bound one
    ``dict[int, str]``, matching the two shapes. Each annotation is followed
    by its attribute docstring, the entry's ``doc`` (gh-2606) -- how a
    ``.pyi`` documents a module attribute. Returns ``""`` for no entries.

    The template supplies the newline that ends the block, so this returns
    one trailing newline: the blank line before ``@final`` is then the same
    whether or not an enum is published, which the formatter requires.

    >>> from just_makeit._config import EnumChoices as E
    >>> print(publish_pyi(publication(["k"], {"k": E(["a"], doc="Kinds.")})))
    K: tuple[str, ...]
    \"\"\"Kinds.\"\"\"
    <BLANKLINE>
    """
    lines: list[str] = []
    for e in entries:
        lines.append(
            f"{e['py']}: "
            + ("tuple[str, ...]" if e["dense"] else "dict[int, str]")
        )
        # The one summary-docstring emitter, at module level, so a long
        # `doc` is wrapped to the column target as a property's is.
        lines += summary_docstring(e["doc"], indent=0)
    return "\n".join(lines) + "\n" if lines else ""


def default_c(
    ename: str, choice: str, enums: "dict[str, list[str]] | None"
) -> str:
    """The C value of a manifest default *choice*, written at codegen time.

    Its constant when the enum binds constants (gh-1450), else its
    position. A default naming no choice falls back to the first, as the
    composer's segment defaults always have.

    >>> default_c("k", "b", {"k": ["a", "b"]})
    '1'
    >>> default_c("k", "zz", {"k": ["a", "b"]})
    '0'
    """
    values = list((enums or {}).get(ename, []))
    i = values.index(choice) if choice in values else 0
    consts = constants_of(enums, ename)
    return consts[i] if consts else str(i)


def name_expr(
    ename: str,
    acc: str,
    enums: "dict[str, list[str]] | None",
    *,
    prefix: str = "",
) -> str:
    """A C expression for the choice string of the int at *acc*.

    For a context that needs an EXPRESSION -- a serializer's
    ``cJSON_AddStringToObject(obj, key, <here>)``. Indexing is exact only
    while position is the C int; with constants (gh-1450) it is the
    :func:`reverse_name` lookup :func:`render_tables` emits, which yields
    ``NULL`` for a value that is none of the choices.

    >>> name_expr("kind", "g->kind", {"kind": ["a"]})
    '_enum_kind[g->kind]'
    """
    _, table = symbols(prefix, ename)
    if constants_of(enums, ename):
        return f"{reverse_name(prefix, ename)}({acc})"
    return f"{table}[{acc}]"


def decode_c(
    pname: str,
    ename: str,
    acc: str,
    enums: "dict[str, list[str]] | None",
    *,
    prefix: str = "",
    indent: str = "    ",
) -> str:
    """Statements ending in a ``return``: the C int at *acc* as its string.

    The reverse of :func:`validate_c`, and the one emitter for it. There were
    four: an object property and a handle field range-checked the int, and
    both composer getters indexed the table blind -- reading past it on any
    value C held outside it. C owns the stored value (it is often decoded
    from a file), so an unknown one is input, not an invariant.

    With constants (gh-1450) the table is SEARCHED, since a value is no
    longer an index; without, it is range-checked and indexed, byte-for-byte
    what the checked faces emitted before.
    """
    _, table = symbols(prefix, ename)
    choices = (enums or {}).get(ename, [])
    n = len(choices)
    if constants_of(enums, ename):
        return (
            f"{indent}long _v = (long)({acc});\n"
            f"{indent}const char *_s = {reverse_name(prefix, ename)}(_v);\n"
            f"{indent}if (!_s) {{\n"
            f"{indent}    PyErr_Format(PyExc_ValueError,\n"
            f'{indent}        "{pname} holds {ename} value %ld, which is none'
            f' of"\n'
            f'{indent}        " its choices", _v);\n'
            f"{indent}    return NULL;\n"
            f"{indent}}}\n"
            f"{indent}return PyUnicode_FromString(_s);"
        )
    return (
        f"{indent}long _v = (long)({acc});\n"
        f"{indent}if (_v < 0 || _v >= {n}) {{\n"
        f"{indent}    PyErr_Format(PyExc_ValueError,\n"
        f'{indent}        "{pname} holds out-of-range {ename} value %ld"\n'
        f'{indent}        " (valid: 0..{n - 1})", _v);\n'
        f"{indent}    return NULL;\n"
        f"{indent}}}\n"
        f"{indent}return PyUnicode_FromString({table}[_v]);"
    )


def choices_suffix(ename: str, enums: "dict[str, list[str]] | None") -> str:
    """`` (choices: a, b, c)`` for the refusal message, or ``""``.

    gh-1026 ask 1, and the reason this function exists rather than a literal at
    each site: three of the four faces named no choices, so the same manifest
    produced two wordings of one refusal depending on which surface the enum
    was declared on.

    Empty when the registry is absent — the ``jm bind`` reflection path has no
    manifest to read ``[[enum]]`` from, and a suffix reading ``(choices: )``
    would be worse than none.

    Examples
    --------
    >>> choices_suffix("kind", {"kind": ["none", "rs"]})
    ' (choices: none, rs)'
    >>> choices_suffix("kind", None)
    ''
    >>> choices_suffix("kind", {"kind": []})
    ''
    """
    joined = ", ".join((enums or {}).get(ename, []))
    return f" (choices: {joined})" if joined else ""


def validate_c(
    pname: str,
    ename: str,
    enums: "dict[str, list[str]] | None",
    *,
    prefix: str = "",
    src: str = "",
    result: str = "",
    fail: str = "return NULL;",
    cleanup: str = "",
    indent: str = "    ",
    cli_flag: str = "",
) -> str:
    """The call site: look the choice up, raise naming the choices, or pass on.

    One emitter for what were four near-identical blocks, so the refusal a
    caller meets does not depend on which surface the enum was declared on.

    Parameters
    ----------
    pname : str
        The name in the message — the *declared* name, which the caller sees.
    src : str, optional
        The C expression holding the choice string, when it is not *pname*.
        A property setter has already pulled it out as ``s``/``_s``, and the
        message must still name the field rather than the local: the two are
        separate questions and were separate literals at every site.
    ename : str
        The ``[[enum]]`` name, used to pick the table and the choices.
    enums : dict or None
        The registry. ``None`` drops the choices suffix — see
        :func:`choices_suffix`.
    prefix : str, optional
        Symbol namespace; see :func:`symbols`.
    result : str, optional
        Name of the ``int`` local to declare. Defaults to ``_arg_<pname>``,
        which three faces already used; the composer's serializer spells it
        ``_e_<pname>`` and passes that.
    fail : str, optional
        The statement that leaves the wrapper. ``return NULL;`` in a
        ``PyCFunction``; ``return -1;`` in an ``initproc``, where a hard-coded
        ``NULL`` compiles and reports *success*.
    cleanup : str, optional
        Statements to run before *fail* — releasing arrays or path objects
        acquired earlier in the same parse block. Appended on the message line,
        as each face already did.
    indent : str, optional
        Leading whitespace for the block.
    cli_flag : str, optional
        The flag the choice arrives as on a generated C command line,
        without its ``--``. A command line has no exception to raise, so the
        refusal is printed to stderr instead, as ``<prog>: --<flag>:
        invalid choice '<s>' (choices: ...)`` -- the form a generated C
        command line refuses any flag in -- and *fail* (``return 2;``) ends
        the program (gh-2140). ``argv`` must be in scope.

    Returns
    -------
    str
        C source, with no trailing newline.

    Examples
    --------
    >>> c = validate_c("gap", "gap", {"gap": ["auto", "off"]}, src="_s",
    ...                result="_v", fail="return 2;", cli_flag="gap")
    >>> "--gap: invalid choice '%s' (choices: auto, off)" in c
    True
    >>> "PyErr_Format" in c, "return 2;" in c
    (False, True)
    """
    index_fn, table = symbols(prefix, ename)
    var = result or f"_arg_{pname}"
    expr = src or pname
    suffix = choices_suffix(ename, enums)
    # gh-1450: with constants, the lookup's result is an INDEX and never a
    # value, so its -1 cannot collide with a legal constant -- every
    # negative one is reachable. The value is read from the table after.
    # gh-2948: the index local is marked in FRONT of *var*. Marked behind,
    # `k`'s was `_arg_k_i`, which is param `k_i`'s own value.
    idx = f"_idx{var}" if constants_of(enums, ename) else var
    if cli_flag:
        report = (
            f'{indent}    fprintf(stderr, "%s: --{cli_flag}: invalid choice'
            f" '%s'{suffix}\\n\", argv[0], {expr});{cleanup}\n"
        )
    else:
        report = (
            f"{indent}    PyErr_Format(PyExc_ValueError,\n"
            f"{indent}        \"invalid {pname} '%s'{suffix}\","
            f" {expr});{cleanup}\n"
        )
    out = (
        f"{indent}int {idx} = {index_fn}({table}, {expr});\n"
        f"{indent}if ({idx} < 0) {{\n"
        f"{report}"
        f"{indent}    {fail}\n"
        f"{indent}}}"
    )
    if idx != var:
        values = values_name(prefix, ename)
        out += f"\n{indent}int {var} = {values}[{idx}];"
    return out
