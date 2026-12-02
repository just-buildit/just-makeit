"""
_object.py — `just-makeit object` command.

Adds a Python type to an existing project:

  Standalone (own .so):
    just-makeit object gain                  # no --module -> standalone
    from my_pkg import Gain

  In-module (shared .so subpackage):
    just-makeit object fir --module filter   # grouped under filter subpackage
    from my_pkg.filter import Fir
"""

from __future__ import annotations

from . import _textio

import ast as _ast
import copy
import posixpath
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterable, Iterator, NamedTuple

from . import _color as Color
from . import _borrow
from . import _config as C
from . import _csym as CSYM
from . import _enumc
from ._docstring import (
    STUB_TARGET_WIDTH,
    class_import_line,
    class_import_path,
)
from . import _modplatforms
from . import _procglobal
from . import _context as Ctx
from . import _record
from . import _libwiring as W
from . import _render as R
from . import _report
from . import _targets
from . import _stubs as S
from . import _incpath as INC
from ._builtins import (
    builtin_member_docs,
    builtin_owned_members,
    unowned_slots,
    overridden_builtin_slots,
)
from ._init import (
    MODULES_SENTINEL,
    _make_component_ctx,
    _to_title,
    _write,
    component_core_libs,
    dep_core_libs as _dep_core_libs,
    ensure_parent_packages,
    splice_cmake_component as _splice_cmake_component,
)
from ._docstring import (
    DoxyBlock,
    extract_doc_blocks,
    extract_member_docs,
    extract_struct_doc_blocks,
    extract_struct_member_docs,
    struct_members_key,
    member_doc_key,
    header_default,
    inherit_ctor_params,
    is_scaffold_doc,
    declared_max_outs,
    max_out_arity_key,
    max_out_declared_key,
    max_out_is_declared,
    max_out_is_state_only,
    parse_doxygen_block,
    scan_max_out_arity,
)
from ._context._parse import _build_ml_doc
from ._context._destroy import PARK_FIELD
from . import _inflight
from ._perprocess import Bounded, per_process
from ._keys import truthy

# When `jm apply` regenerates glue, it replays the scaffold into a throwaway
# temp tree whose headers carry only template Doxygen. Docstring derivation
# must instead read the REAL project's sacred `_core.h`, so apply sets this
# override to the real project root for the duration of the replay.
_DOC_ROOT_OVERRIDE: Path | None = None

# gh-2344: which project's sacred binding fragments a render reads to decide
# what the module aggregator may publish. `status` deletes every fragment
# from its scratch copy (gh-767) so the replay renders jm's current one for
# comparison; the aggregator a real `apply` writes is decided by the fragment
# that will actually be compiled, which is the user's. `status` sets this to
# the real project for the duration of its replay; unset, the replay's own
# root (`_DOC_ROOT_OVERRIDE`) is the project.
_FRAGMENT_ROOT_OVERRIDE: Path | None = None

# gh-2948: the project's manifest, as the replay loaded it. What jm may write
# in the real tree (`status_allow`) is the project's to say, and the replay's
# own manifest does not. Set for the replay, so no render loads a manifest.
_REPLAYED_CFG: "dict | None" = None


# A project-local include: `#include "psd/psd_core.h"`. Angle-bracket includes
# are system or third-party headers and are never followed.
_LOCAL_INCLUDE_RE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*"([^"]+)"', re.M)

# Parsed member docs per header file. `jm apply` re-derives for every object,
# and a shared header (doppler's `measure/measure_core.h`) is included by many
# of them, so without this the same file is read and regex-scanned once per
# object — the shape of the quadratic that made apply hang in gh-698.
#
# Keyed on identity AND stat, because a test (or a user mid-session) can
# rewrite a header between two applies in one process; a path-only key would
# serve the pre-edit text and the edit would look like it did nothing.
# Per process (gh-2244): the in-process runner empties it before each
# command, as a new process would start.
_MEMBER_DOC_CACHE: dict[
    tuple[Path, int, int], tuple[dict, str, dict, dict]
] = per_process({})


def _header_member_docs(
    path: Path,
) -> tuple[dict[str, str], str, dict, dict[str, str]]:
    """``(member_docs, text, struct_docs, struct_blocks)`` for one header.

    Memoized, keyed on path+mtime+size. *struct_docs* is gh-1300's
    per-struct map, and *struct_blocks* gh-2283's block each struct opens
    with, both parsed in the same pass so a shared header is still scanned
    once.
    """
    st = path.stat()
    key = (path, st.st_mtime_ns, st.st_size)
    hit = _MEMBER_DOC_CACHE.get(key)
    if hit is None:
        body = path.read_text(encoding="utf-8", errors="replace")
        hit = (
            extract_member_docs(body),
            body,
            extract_struct_member_docs(body),
            extract_struct_doc_blocks(body),
        )
        _MEMBER_DOC_CACHE[key] = hit
    return hit


def _resolve_quoted_include(
    root: Path, here: "Path | None", rel: str
) -> "Path | None":
    """The project header ``#include "rel"`` names, or ``None`` (gh-2779).

    A C compiler looks for a quoted include beside the including file first,
    then along ``-I``. *here* is the including header's directory, ``None``
    when there is no file; *root* is the resolved ``native/inc``. Only a
    file inside *root* is returned: an absolute path, or one that climbs out
    of the include directory, names no project header (gh-2781).

    >>> _resolve_quoted_include(Path("/inc"), None, "/usr/include/x.h") is None
    True
    """
    # An absolute *rel* makes `base / rel` that path, so the one containment
    # test below refuses it as it refuses a `../` that climbs out.
    for base in ([here] if here is not None else []) + [root]:
        path = (base / rel).resolve()
        if path.is_relative_to(root) and path.is_file():
            return path
    return None


def _included_member_docs(
    inc_root: Path, text: str, origin: "Path | None" = None
) -> tuple[dict[str, str], dict[str, dict[str, str]], dict[str, str]]:
    """Member docs from the project headers *text* includes (gh-724).

    A struct a component returns is often declared in a *shared* header that
    the component's own header includes — doppler's `tonemeas_core.h` includes
    `measure/measure_core.h`, where `tone_meas_t` and its per-field comments
    actually live. Reading only the sacred header meant the `///<` fallback
    that gh-671 gave properties could never reach a result record's fields,
    so the same sentence had to be restated as a manifest ``doc=``.

    Deliberately narrow, and each limit is load-bearing:

    - **Member docs only.** Declaration blocks stay owned by the component's
      own header. Following includes for those would let one component's
      `@brief` land on another's method of the same name.
    - **Quoted, project-local includes only**, resolved as a C compiler
      resolves them: the including header's own directory first, then
      ``native/inc`` (gh-2779). *origin* is the directory of the header
      *text* came from; ``None`` when *text* is not a file's (a list of
      ``-I``-relative includes). A system header cannot document this
      project's fields, so a path that resolves outside ``native/inc`` --
      an absolute ``#include "/usr/include/x.h"``, or a ``../`` that climbs
      out -- is not read (gh-2781).
    - **Transitive, with a visited set**, because a shared header may itself
      include the one holding the struct. Cycles are the normal case in C
      (every header has an include guard), so the set is required, not a
      precaution.

    The caller merges these *under* the sacred header's own, so a name declared
    in both keeps the component's own text — the same "nearest wins" rule the
    rest of derivation follows.

    Returns ``(by_name, by_struct, struct_blocks)``. *by_name* is the
    bare-name map above, which an enumerator may use; a struct FIELD must use
    *by_struct*, because following includes is exactly what let an unrelated
    struct's same-named field document a property (gh-1300). *struct_blocks*
    is the raw Doxygen block each struct definition opens with, by struct
    name (gh-2283): what a composer's source type says about itself.
    """
    out: dict[str, str] = {}
    structs: dict[str, dict[str, str]] = {}
    blocks: dict[str, str] = {}
    seen: set[Path] = set()
    root = inc_root.resolve()
    pending: list[tuple[str, Path | None]] = [(text, origin)]
    while pending:
        body_text, here = pending.pop()
        for rel in _LOCAL_INCLUDE_RE.findall(body_text):
            path = _resolve_quoted_include(root, here, rel)
            if path is None or path in seen:
                continue
            seen.add(path)
            docs, body, by_struct, by_block = _header_member_docs(path)
            pending.append((body, path.parent))
            for name, doc in docs.items():
                out.setdefault(name, doc)
            for sname, fields in by_struct.items():
                structs.setdefault(sname, fields)
            for sname, raw in by_block.items():
                blocks.setdefault(sname, raw)
    return out, structs, blocks


def _struct_member_blocks(
    inc_root: Path, text: str, origin: "Path | None" = None
) -> dict:
    """The per-struct member-doc entry of a doc-block map (gh-1300, gh-2778).

    The ONE place a header's struct field docs join its doc blocks, for an
    object's header (:func:`_load_doc_blocks`) and a module's
    (:func:`_load_module_doc_blocks`) alike: a record field with no ``doc``
    reads its struct's member doc from here, whichever face the record
    belongs to. Two copies of this merge is how gh-2778 happened -- the
    object's followed the header's includes (gh-724), and the module's,
    written later, read only the module header, so a struct declared in a
    header the module header includes documented none of its fields.

    *text* is the header's own text and *origin* its directory; its quoted
    project includes, resolved beside it and then under *inc_root*
    (gh-2779), are followed through :func:`_included_member_docs`
    (transitive, cycle-safe, never a system header). The header's own
    definition of a struct name wins. Every Doxygen member style the parser
    reads is honored: a leading ``/** */``, a trailing ``/**<`` or ``///<``.
    Only structs with a documented field are kept, and the entry is present
    only when one is: a freshly scaffolded header must still load as an
    empty map (gh-666).

    Returns ``{struct_members_key(): {struct: {field: doc}}}`` or ``{}``.

    Examples
    --------
    >>> own = "typedef struct { int n; /**< Own. */ } a_t;"
    >>> _struct_member_blocks(Path("/nonexistent"), own)[
    ...     struct_members_key()]
    {'a_t': {'n': 'Own.'}}
    >>> _struct_member_blocks(Path("/nonexistent"), "struct a { int n; };")
    {}
    """
    _, included, _ = _included_member_docs(inc_root, text, origin)
    structs = {
        k: v
        for k, v in {**included, **extract_struct_member_docs(text)}.items()
        if v
    }
    return {struct_members_key(): structs} if structs else {}


def _load_doc_blocks(
    root: Path,
    obj: str,
    cfg: "dict | None" = None,
    *,
    owner: "INC.Owner | None" = None,
) -> dict:
    """Parse Doxygen comments from the sacred ``<obj>_core.h``.

    Returns ``{c_function_name: DoxyBlock}`` for every documented declaration,
    or ``{}`` when the header is absent or carries no usable comments. The
    header is the single source of truth for docstrings; generators derive
    Python docs from these blocks and fall back to name-based stubs otherwise.

    *owner* is the project the header's TREE is in -- its layout and its
    symbol stem -- when no manifest at *root* says so: `jm bind` on a bare
    ``native/`` reads them off the tree (gh-1895). By default the manifest
    at the doc root answers.
    """
    doc_root = _DOC_ROOT_OVERRIDE or root
    tree = doc_root if owner is None else owner
    # Includes inside the header resolve from the -I directory.
    inc_root = INC.inc_dir(doc_root)
    header = INC.core_h(doc_root, obj, tree)
    if not header.exists():
        # gh-1951: a manifest `doc` needs no header to be carried.
        known = cfg if cfg is not None else INC.manifest(tree)
        return builtin_member_docs(known, obj, {})
    text = header.read_text(encoding="utf-8")
    raw = extract_doc_blocks(text)
    out: dict = {}
    # gh-671: trailing `///<` / `/**<` member docs ride in the same map under a
    # reserved key. They are not declaration blocks, so the scaffold-brief
    # filter below does not apply to them — jm never scaffolds a member doc, so
    # anything found here was written by a human.
    #
    # gh-724: included project headers first, so the component's own header
    # overwrites them below and wins any name it declares itself.
    _inc_by_name, _, _ = _included_member_docs(inc_root, text, header.parent)
    for _mname, _mdoc in _inc_by_name.items():
        out[member_doc_key(_mname)] = DoxyBlock(brief=_mdoc)
    for _mname, _mdoc in extract_member_docs(text).items():
        out[member_doc_key(_mname)] = DoxyBlock(brief=_mdoc)
    # gh-1300: the per-struct map. This, not the bare-name map above, is what
    # a struct FIELD's documentation is read from -- through the one lookup a
    # module header's records read too (gh-2778).
    out.update(_struct_member_blocks(inc_root, text, header.parent))
    # gh-1591: a declaration's C name starts with the object's STEM.
    stem = CSYM.stem(tree, obj)
    # gh-1651: the class the header was rendered with, so its `reset`
    # boilerplate (which names the CLASS) is recognised under a class_name.
    # From *cfg* when the caller renders from one: at `jm object` time the
    # manifest on disk does not hold the new object yet, and a scaffold that
    # read the brief as authored while `apply` read it as jm's disagreed.
    manifest = cfg if cfg is not None else INC.manifest(tree)
    cls = C.resolved_class_name(manifest, obj)
    members = _method_members(manifest, obj, stem)
    for cname, block_text in raw.items():
        # The members a declaration may document, for the triviality check:
        # the name with the stem_ prefix stripped (e.g. ddc_execute ->
        # execute), and the manifest's method when one binds this symbol --
        # a block jm would scaffold for either is jm's.
        verbs = {
            cname[len(stem) + 1 :] if cname.startswith(stem + "_") else cname
        }
        if cname in members:
            verbs.add(members[cname])
        parsed = parse_doxygen_block(block_text)
        if parsed is None:
            continue
        if any(
            _is_scaffold_brief(obj, verb, parsed, cls, csym=stem)
            for verb in verbs
        ):
            continue
        out[cname] = parsed
    # gh-761: the `_max_out` prototypes' arity, from the same header read.
    # Not a doc block, but it rides the same map for the same reason the
    # member docs above do — see `_docstring.max_out_arity_key`.
    #
    # Only when non-empty: a freshly scaffolded header derives nothing, and
    # callers (and gh-666's test) read an empty map as "this header says
    # nothing yet". A key whose value is an empty set would make that false
    # while meaning exactly the same thing.
    # gh-2680: the scans are told the capacity functions the manifest's
    # methods resolve to; a named one need not end in `_max_out`.
    _named = C.max_out_symbols(manifest, obj)
    _arity = scan_max_out_arity(text, _named)
    if _arity:
        out[max_out_arity_key()] = _arity
    # gh-2184: and which list-of-records methods' `_max_out` it declares,
    # from the same scan, under the same only-when-non-empty rule. That
    # capacity is the author's to declare, and this is how the binding sees
    # that they did. ONLY those: jm declares every `variable_output`
    # method's `_max_out` itself, nothing reads them from here, and a map
    # they made non-empty reads as an authored header to `apply`, whose
    # post-replay re-render it would then trigger for every such project.
    # gh-2233: and every `no_count` method's, whose binding refuses a
    # declaration that still takes a count -- which the arity set alone
    # cannot tell from no declaration at all. Its accepted declaration is
    # state-only, so it is in the arity set already and makes nothing
    # non-empty that was not.
    _lists = {
        C.method_max_out_symbol(stem, m)
        for m in C.methods(manifest, obj)
        + [m for v in C.views(manifest, obj) for m in C.view_methods(v)]
        if _record.is_record_list(m) or truthy(m.get("no_count"))
    }
    _declared = declared_max_outs(text, _named) & _lists
    if _declared:
        out[max_out_declared_key()] = _declared
    # gh-2681: a view whose constructor another object's core owns
    # (`create_core`) is documented from THAT header -- the one place its
    # Doxygen can be, since jm declares it nowhere else. Read here, where
    # every face that documents the view (binding, stub, doc sync, `status
    # --docs`) loads the parent's blocks, so none can miss it.
    for _v in C.views(manifest, obj):
        _home = C.view_create_core(manifest, obj, _v)
        if _home == obj:
            continue
        _hh = INC.core_h(doc_root, _home, tree)
        if not _hh.exists():
            continue
        _vraw = extract_doc_blocks(_hh.read_text(encoding="utf-8"))
        _vblock = _vraw.get(_v["create_fn"])
        _vparsed = parse_doxygen_block(_vblock) if _vblock else None
        if _vparsed is not None:
            out[_v["create_fn"]] = _vparsed
    # gh-1951: a doc a built-in alone can carry rides the same map.
    return builtin_member_docs(manifest, obj, out)


def init_param_drift(
    cfg: dict, root: Path, obj: str
) -> list[tuple[str, str, str]]:
    """Init-params whose manifest default disagrees with the header's own.

    Returns ``(name, manifest_default, header_default)`` for every
    ``init_params`` entry whose manifest ``default`` and the sacred
    ``<obj>_core.h`` create()'s ``@param name ... (default: X)`` numerically
    disagree (gh-442) — jm juxtaposes both sources when building the ``.pyi``
    docstring, so an out-of-band edit to just one of them (a manifest default
    retuned, or hand doc left stale, or vice versa) silently reads as
    corruption in the generated stub with no other signal. Best-effort:
    either side missing, or not parseable as a number, is skipped rather than
    reported — a false negative here is fine, a false positive is not.
    """
    doc_blocks = _load_doc_blocks(root, obj, cfg)
    create_blk = doc_blocks.get(CSYM.create_name(CSYM.stem(cfg, obj)))
    if create_blk is None:
        return []
    drift: list[tuple[str, str, str]] = []
    for name, _ctype, dflt, *_rest in C.init_params(cfg, obj):
        if not dflt:
            continue
        hdr_dflt = header_default(create_blk.param_desc(name))
        if hdr_dflt is None:
            continue
        try:
            if float(dflt) == float(hdr_dflt):
                continue
        except ValueError:
            continue
        drift.append((name, dflt, hdr_dflt))
    return drift


def undeclared_max_out_fn(
    cfg: dict, root: Path, obj: str
) -> "list[tuple[str, str]]":
    """List-of-records methods whose ``max_out_fn`` the header lacks.

    gh-2680. A list of records sizes its result by a capacity function only
    when the AUTHOR declares one (gh-2184): jm never declares or stubs it
    for that shape, derived or named, because a stub's ``return 0`` would
    size every call's buffer to nothing and drop every record -- the fixed
    ``max_results`` buffer is the safe answer until the author writes it.
    That holds for a named function too. What a name adds is a statement:
    the key says "size by this", so until the header declares it the key is
    inert, and that is said rather than left silent -- by ``status`` (a
    note) and by ``apply`` (a warning). Returns ``(method, max_out_fn)``.
    """
    from ._record import is_record_list

    rows = [
        (m, mo)
        for m, _view in C._capacity_rows(cfg, obj)
        if is_record_list(m) and (mo := m.get("max_out_fn"))
    ]
    if not rows:
        return []
    doc_blocks = _load_doc_blocks(root, obj, cfg)
    return [
        (m.get("name", "?"), mo)
        for m, mo in rows
        if not max_out_is_declared(doc_blocks, mo)
    ]


def inert_pass_capacity(
    cfg: dict, root: Path, obj: str
) -> list[tuple[str, str]]:
    """Methods whose ``pass_capacity`` opt-in cannot take effect (gh-921).

    Returns ``(method_name, c_symbol)`` for every ``[[<obj>.methods]]`` entry
    sitting in the gh-920 seam: ``pass_capacity`` is set in the manifest, the
    sacred header still declares the pre-gh-607 ``<c_fn>_max_out(state)``, and
    ``exact_max_out`` is absent.

    gh-920 made that combination *safe* — a bound that cannot see the call is
    no longer trusted as a per-call one, so the allocation keeps the historical
    ``max(max_out, n)`` clamp instead of truncating the caller's request. It
    did not make it *visible*: the author asked for the exact allocation, got
    the clamped one, and nothing said so. Short of reading the generated glue
    there is no signal, which is what this reports.

    Both inputs are read, never inferred — the arity comes from the header's
    own declaration and the flag from the manifest — so this cannot be wrong
    about a method it names. It is therefore a note rather than a warning, and
    :mod:`_status` neither counts it as drift nor gates on it.

    ``exact_max_out`` is excluded because it is the documented way *out* of the
    seam: it is the author asserting the bound holds for any call, and it drops
    the clamp on its own (see :func:`_context._methods._capacity_exprs`). A
    method carrying it has the exact allocation it opted into, so there is
    nothing to report.

    Only ``variable_output`` methods are considered: ``_capacity_exprs`` runs on
    that path alone, so ``pass_capacity`` elsewhere has no allocation to be
    inert about.

    Best-effort in the same direction as :func:`init_param_drift` — a header
    that is absent or declares no ``max_out`` at all yields nothing, because
    :func:`~._docstring.max_out_is_state_only` is False without a declaration
    to read. A method jm has not scaffolded yet keeps gh-607's count-bearing
    default and is not in the seam.
    """
    doc_blocks = _load_doc_blocks(root, obj, cfg)
    if not doc_blocks:
        return []
    inert: list[tuple[str, str]] = []
    for m in C.methods(cfg, obj):
        if not truthy(m.get("pass_capacity")) or truthy(
            m.get("exact_max_out")
        ):
            continue
        # gh-2233: a `no_count` method's state-only bound IS its per-call
        # bound -- the call has no count -- so its `pass_capacity` is live
        # (`_context._methods`' `_moc_state_only`), not in the seam.
        if truthy(m.get("no_count")):
            continue
        if not truthy(m.get("variable_output")):
            continue
        name = m.get("name", "")
        c_fn = C.method_c_symbol(CSYM.stem(cfg, obj), m)
        if max_out_is_state_only(
            doc_blocks, C.method_max_out_symbol(CSYM.stem(cfg, obj), m)
        ):
            inert.append((name, c_fn))
    return inert


def _load_module_doc_blocks(root: Path, module: str) -> dict:
    """Parse Doxygen for a module's free functions from ``<module>_core.h``.

    Mirrors :func:`_load_doc_blocks` but for ``[[module.X.functions]]``
    declarations, whose Doxygen lives in
    ``native/inc/<module>/<module>_core.h`` keyed by the **bare** function
    name (no ``<obj>_`` prefix). Returns ``{c_function_name: DoxyBlock}``, or
    ``{}`` when the header is absent or carries no usable comments — so a
    freshly scaffolded function (jm injects only a bare declaration, no
    Doxygen) falls back to the name-based stub, preserving idempotence.
    """
    doc_root = _DOC_ROOT_OVERRIDE or root
    # gh-983: the header is named for the cname, not the dotted id. Using the
    # id made this the quietest member of that family — the header is simply
    # not found, the documented `{}` fallback fires, and every function in a
    # dotted module gets the name-based stub docstring while its authored
    # Doxygen sits in the header unread. Nothing fails; the docs are just
    # worse, forever.
    cname = C.module_paths(module).cname
    header = INC.core_h(doc_root, cname)
    if not header.exists():
        return {}
    text = header.read_text(encoding="utf-8")
    raw = extract_doc_blocks(text)
    out: dict = {}
    for cname, block_text in raw.items():
        parsed = parse_doxygen_block(block_text, name=cname)
        if parsed is None:
            continue
        # The obj-lifecycle scaffold templates never match a free-function
        # brief, so this is a harmless guard against any boilerplate.
        if _is_scaffold_brief(module, cname, parsed):
            continue
        out[cname] = parsed
    # gh-2755: a function returning one record documents its fields from
    # the struct's own member docs, as a method's record does (gh-1300):
    # wherever the struct is declared among the module header and the
    # project headers it includes, through the one lookup (gh-2778).
    out.update(
        _struct_member_blocks(INC.inc_dir(doc_root), text, header.parent)
    )
    return out


def _is_scaffold_brief(
    obj: str, verb: str, block, cls: str = "", *, csym: str = ""
) -> bool:
    """True if *block* is just jm's own scaffold-template Doxygen.

    Thin owner-aware wrapper over :func:`_docstring.is_scaffold_doc`, which is
    the single definition of what jm's own boilerplate looks like (gh-666).
    This once carried its own copy of the template set; the copy predated the
    equivalent check inside ``parse_doxygen_block``, and the two disagreed —
    the parser recognised ``@brief <verb>.`` only for a block with no
    ``@param`` at all, so the method skeleton, which does carry generated
    ``@param`` lines, was derived into the ``.pyi`` as if authored.
    """
    return is_scaffold_doc(block, verb, obj, cls, csym=csym)


def _method_members(cfg: dict, obj: str, stem: str) -> "dict[str, str]":
    """``{c_symbol: method_name}`` for every method *obj*'s manifest binds.

    The map `jm method` stamps its doc skeleton from: the symbol through
    :func:`_config.method_c_symbol`, the ``@brief <name>.`` from the
    method's Python name. Reading a declaration's member back by stripping
    the stem agrees with it only for a derived symbol; an ``fn`` override
    (``o_custom_m2`` for ``m2``) left jm's own ``@brief m2.`` judged
    against ``o_custom_m2`` and derived as authored -- by `apply`, while the
    verb, rendering before the skeleton existed, used the name fallback
    (gh-2071). A view's own methods share the object's core, so they are
    read too (gh-1012's signature override is the same shape).

    Examples
    --------
    >>> cfg = {"o": {"methods": [{"name": "m2", "fn": "o_custom_m2"},
    ...                          {"name": "tune"}]}}
    >>> _method_members(cfg, "o", "p_o")
    {'o_custom_m2': 'm2', 'p_o_tune': 'tune'}
    """
    entries = C.methods(cfg, obj) + [
        m for v in C.views(cfg, obj) for m in C.view_methods(v)
    ]
    out: "dict[str, str]" = {}
    for m in entries:
        if m.get("name"):
            out.setdefault(C.method_c_symbol(stem, m), str(m["name"]))
    return out


def _indent_body(body: str, indent: str = "    ") -> str:
    """Indent each non-empty line of *body* with *indent* (default 4 spaces).

    Strips leading/trailing whitespace from the full body first so that TOML
    triple-quoted strings with a leading newline don't produce a blank first
    line.
    """
    return "\n".join(
        indent + line if line.strip() else line
        for line in body.strip().splitlines()
    )


def _make_object_ctx(
    component: str,
    module: str,
    pkg: str,
    version: str,
    state_vars: list[tuple[str, str, str]],
    arg_type: str = "float _Complex",
    return_type: str | None = None,
    perf: bool = False,
    array_args: list[tuple[str, str]] = (),
    no_state: bool = False,
    no_step: bool = False,
    no_reset: bool = False,
    mutable: bool = False,
    step_delegates: bool = False,
    init_params: list[tuple] = (),
    init_post_parse_impl: str = "",
    class_name: str | None = None,
    opaque_fields: list[tuple[str, str]] = (),
    opaque_state: bool = False,
    header_only: bool = False,
    no_ctor_names: "frozenset[str]" = frozenset(),
    controllable: list[tuple[str, str]] = (),
    doc_blocks: dict | None = None,
    block_sizes: "list[int] | None" = None,
    create_fn: str | None = None,
    owner: "INC.Owner" = None,
    str_hints: "dict[str, str] | None" = None,
    reset_impl: bool = False,
    create_impl: bool = False,
    create_why: bool = False,
) -> dict:
    """Build the render ctx for an object (or a view — gh-504).

    *create_why* is the constructor's trailing ``const char **why``
    (gh-2552): the object's `_config.object_create_why`, or a view's own
    `_config.view_create_why`.

    *str_hints* is `_config.state_str_hints` for the object: each array
    state field's ``set_<name>`` appends its hint to the refusal of a
    ``str`` (gh-1761).

    *reset_impl* says the object's ``reset()`` body is the author's, one
    input of `Ctx.reset_is_authors` (gh-1882).

    A view passes ``class_name`` (its Python-facing name) and ``create_fn``
    (its C constructor) while ``component`` stays the parent's, so the ctx
    shares the parent's ``<component>_state_t``/core but registers a distinct
    type built from a different constructor.
    """
    # *owner* is the project the object renders into: its header layout
    # (gh-1583) and its C symbol stem (gh-1591) are both facts about it.
    ctx = _make_component_ctx(component, owner)
    if class_name is not None:
        ctx["Component"] = class_name
    ctx.update(
        {
            "module": module,
            "Module": _to_title(module),
            # gh-2054: where the class imports from, for the doctests
            # `make_step_ctx` writes below. `module` is the id, which names
            # the wrong package once the module declares `package`.
            "module_dir": C.module_package_resolved(
                INC.manifest(owner), module
            ),
            "package": pkg,
            "PACKAGE": pkg.upper(),
            "project": pkg.replace("_", "-"),
            "project_underscore": pkg,
            "version": version,
            # gh-1583: render() refuses a header template without it.
            **INC.ctx_slots(owner),
        }
    )
    ctx.update(Ctx.make_sample_ctx(arg_type, return_type, block_sizes))
    ctx.update(
        Ctx.make_state_ctx(
            ctx["component"],
            ctx["Component"],
            state_vars,
            array_args=array_args,
            no_state=no_state,
            init_params=init_params,
            init_post_parse_impl=init_post_parse_impl,
            opaque_fields=opaque_fields,
            opaque_state=opaque_state,
            header_only=header_only,
            no_ctor_names=no_ctor_names,
            create_fn=create_fn,
            create_why=create_why,  # gh-2552
            no_reset=no_reset,
            # gh-644: reset() was the one built-in whose runtime __doc__ never
            # consulted the header on this path either -- step/steps derived,
            # reset kept the canned literal, from the same parsed blocks.
            doc_blocks=doc_blocks,
            csym=ctx["csym"],
            str_hints=str_hints,
            reset_impl=reset_impl,
            create_impl=create_impl,  # gh-2959
        )
    )
    ctx.update(Ctx.make_perf_ctx(perf))
    # gh-92: keep this default in lockstep with make_sample_ctx via the
    # shared resolver — see Ctx.resolve_return_type's docstring.
    _rt = Ctx.resolve_return_type(arg_type, return_type)
    ctx.update(
        Ctx.make_step_ctx(
            ctx,
            arg_type,
            _rt,
            no_step=no_step,
            mutable=mutable,
            delegate=step_delegates,
            doc_blocks=doc_blocks,
            controllable=controllable,
        )
    )
    return ctx


# A standalone `if(VAR) … endif()` block at the top level of a CMakeLists.
# Group 1 is the whole block, group 2 the guard variable.
_EXTERNAL_BLOCK_RE = re.compile(
    r"(if\s*\(\s*(\w+)\s*\)\n(?:[^\n]*\n)*?endif\s*\(\s*\))",
    re.MULTILINE,
)
# Guards emitted by just-makeit's own templates — never external wiring.
_CMAKE_KNOWN_GUARDS = {"BUILD_PYTHON"}


def _external_cmake_blocks(text: str) -> "list[str]":
    """Return the external ``if(VAR) … endif()`` wiring blocks in *text*.

    A block qualifies when its guard is not one jm itself emits
    (:data:`_CMAKE_KNOWN_GUARDS`) and it carries
    ``target_link_libraries`` / ``target_include_directories`` — i.e. a
    user-added conditional like ``if(DOPPLER_C_LIB)``. These are content
    ``jm apply`` cannot re-derive from the manifest, so the reconcile path
    preserves them across an overwrite (gh-271)."""
    out: list[str] = []
    for m in _EXTERNAL_BLOCK_RE.finditer(text):
        block, guard = m.group(1), m.group(2)
        if guard in _CMAKE_KNOWN_GUARDS:
            continue
        if (
            "target_include_directories" in block
            or "target_link_libraries" in block
        ):
            out.append(block)
    return out


def _copy_external_cmake_blocks(
    root: Path, new_comp: str, new_cmake_path: Path
) -> None:
    """Copy ``if(VAR) … endif()`` blocks from sibling CMakeLists to *new_comp*.

    Looks at ``native/src/*/CMakeLists.txt`` files (excluding the new
    component's own file) for ``if(SOME_VAR)`` blocks that contain
    ``target_include_directories`` or ``target_link_libraries``.  The first
    match is adapted (component name replaced) and appended to *new_cmake_path*
    so the new OBJECT library gets the same external library wiring without
    manual edits.

    This handles projects like doppler-based extensions that set
    ``if(DOPPLER_C_LIB)`` blocks — every new component inherits the same
    conditional include/link paths automatically.
    """
    src_dir = INC.src_root(root)
    if not src_dir.exists():
        return

    # gh-2459: every component's directory, the nested layout's deeper ones
    # included.
    for cmake_file in INC.src_cmakelists(root, C.load(root)):
        if cmake_file.parent.name == new_comp:
            continue
        text = cmake_file.read_text(encoding="utf-8")
        for block in _external_cmake_blocks(text):
            old_comp = cmake_file.parent.name
            adapted = block.replace(old_comp, new_comp)
            existing = new_cmake_path.read_text(encoding="utf-8")
            if adapted not in existing:
                _textio.write_text(
                    new_cmake_path,
                    existing.rstrip("\n") + "\n\n" + adapted + "\n",
                )
                print(f"  update  {new_cmake_path}  (external lib block)")
            return  # one source file is enough


def _import_re(module: "str | None") -> "re.Pattern[str]":
    """Match a ``from .<module> import ...`` line, single- or multi-line.

    The parenthesised alternative is tried first because its ``(`` would
    otherwise be captured as a "name" by the single-line branch (gh#5); its
    ``[^)]*`` spans newlines, so a formatter-wrapped block matches too.
    *module* ``None`` matches a relative import from any submodule.
    """
    mod = r"\w+" if module is None else re.escape(module)
    return re.compile(
        rf"^from \.{mod} import[ \t]*"
        r"(\([^)]*\)|[^\n]*)[^\n]*$",
        re.MULTILINE,
    )


_ALL_RE = re.compile(r"^__all__\s*=\s*\[([^\]]*)\]", re.MULTILINE)


def _parse_import_names(stmt: str) -> list[str]:
    """Names imported by a ``from .x import ...`` statement (either form)."""
    body = re.sub(r"^from \.\w+ import", "", stmt, count=1)
    body = re.sub(r"#[^\n]*", "", body).strip().strip("()")
    out: list[str] = []
    for n in body.split(","):
        name = n.strip()
        if name and name not in out:
            out.append(name)
    return out


#: The marker every jm re-export carries: the imports follow the DLL
#: preamble's statements, so each one is an E402.
_NOQA = "  # noqa: E402"

#: A re-export statement exactly as jm writes it (:func:`_fmt_from_import`,
#: and :func:`_init.ensure_dll_preamble` for a standalone object's):
#: relative, plain names, ``# noqa: E402``, at column 0. One line, or --
#: when that line would pass the column target (gh-2514) -- ruff's
#: parenthesised form, one name per line with a magic trailing comma. The
#: marker sits after the ``(``, where jm and ``ruff check --select I --fix``
#: write it, or after the ``)``, where ``ruff format`` moves it when it
#: wraps a long line first; both are jm's, and both read back the same.
#: Nothing else in an ``__init__.py`` is jm's.
_REEXPORT_RE = re.compile(
    r"^from \.(?P<mod>\w+) import "
    r"(?:(?P<line>\w+(?:, \w+)*)  # noqa: E402"
    r"|\((?P<open>  # noqa: E402)?\n"
    r"(?P<body>(?:    \w+,\n)+)"
    r"\)(?(open)|  # noqa: E402))$",
    re.MULTILINE,
)


def _reexport_names(m: "re.Match[str]") -> list[str]:
    """The names a :data:`_REEXPORT_RE` match imports, in written order."""
    if m.group("line"):
        return m.group("line").split(", ")
    return [n.strip().rstrip(",") for n in m.group("body").splitlines()]


def drop_reexports(text: str, subs: "Iterable[str]") -> str:
    """*text* without jm's re-export statement from each submodule in *subs*.

    gh-2608: a ``reexports`` key that was renamed or removed left its
    ``from .<sub> import ...`` behind, importing a module that no longer
    exists. The caller names only submodules jm's own record says it
    rendered (``[module.X] applied_reexports``, :func:`_config.applied_reexports`)
    and the manifest no longer declares: nothing in the statement tells
    jm's from an author's (gh-342), the record does. Only jm's exact shape
    (:data:`_REEXPORT_RE`, either form) is removed, with its line break, so
    an author's differently spelled import of the same module is left.

    >>> src = ("from .old import a  # noqa: E402\\n"
    ...        "from .new import a  # noqa: E402\\n")
    >>> print(drop_reexports(src, ["old"]), end="")
    from .new import a  # noqa: E402
    """
    subs = set(subs)
    if not subs:
        return text
    for m in reversed(list(_REEXPORT_RE.finditer(text))):
        if m.group("mod") in subs:
            end = m.end() + (1 if text.startswith("\n", m.end()) else 0)
            text = text[: m.start()] + text[end:]
    return text


def prune_reexports(
    text: str, want: "dict[str, list[str]]"
) -> "tuple[str, list[str]]":
    """*text* with jm's re-export statements cut to the names jm renders now.

    gh-2616: the package ``__init__.py`` imports each standalone object as
    ``from .<comp> import <Class>``, and a changed ``class_name`` left the
    old statement in place -- importing a class the extension no longer
    has -- while every `apply` added one more statement for the new name,
    because only the first ``from .<comp>`` was read. *want* maps each
    submodule jm renders an import from (the component is in the manifest,
    so the statement is jm's) to the names it imports now. Every statement
    in jm's shape (:data:`_REEXPORT_RE`) from such a submodule keeps only
    those names, each once across the file; one left with none is removed.
    Returns the text and the names dropped, which the caller takes out of
    ``__all__``.

    >>> src = ("from .priv import Priv  # noqa: E402\\n"
    ...        "from .priv import _Priv  # noqa: E402\\n"
    ...        "from .priv import _Priv  # noqa: E402\\n")
    >>> text, dropped = prune_reexports(src, {"priv": ["_Priv"]})
    >>> print(text, end=""); dropped
    from .priv import _Priv  # noqa: E402
    ['Priv']
    """
    seen: "dict[str, set[str]]" = {}
    dropped: "list[str]" = []
    out: "list[str]" = []
    pos = 0
    for m in _REEXPORT_RE.finditer(text):
        mod = m.group("mod")
        if mod not in want:
            continue
        names = _reexport_names(m)
        done = seen.setdefault(mod, set())
        keep = [n for n in names if n in want[mod] and n not in done]
        done |= set(keep)
        dropped += [n for n in names if n not in want[mod]]
        if keep == names:
            continue
        out.append(text[pos : m.start()])
        if keep:
            out.append(_fmt_from_import(mod, keep))
            pos = m.end()
        else:
            pos = m.end() + (1 if text.startswith("\n", m.end()) else 0)
    out.append(text[pos:])
    return "".join(out), dropped


def sort_reexports(text: str, owned: "Iterable[str]") -> str:
    """*text* with jm's re-export statements in isort order (gh-2571), each
    written in its canonical form (gh-2514).

    ruff's isort rule (``I001``) wants a block of imports sorted by module
    and the names in each sorted by type (CONSTANTS, Classes, the rest),
    each naturally ordered -- ``w2`` before ``w10``, ``Stage2`` before
    ``Stage10``. jm appended a new object's line after the last one and
    its name after the last name, so a package re-exported in the order its
    objects were added.

    Only jm's own statements move: the exact shapes jm writes
    (:data:`_REEXPORT_RE`), importing from a submodule in *owned* -- the
    ones jm re-exports from. An ``__init__.py`` is a merge target that
    holds the author's code too (:func:`_pyfmt.generated_py_files`), and an
    author's line can take jm's shape. Each run of consecutive jm
    statements is sorted where it stands and re-emitted through
    :func:`_fmt_from_import`, so a statement that grew past the column
    target is wrapped and one a formatter wrapped reads back to jm's form;
    an author line is never moved or rewritten. Idempotent.

    >>> src = ("from ._version import v  # noqa: E402\\n"
    ...        "from .w10 import W10  # noqa: E402\\n"
    ...        "from .w2 import W2  # noqa: E402\\n"
    ...        "from .m import clamp, Stage10, Stage2  # noqa: E402\\n")
    >>> print(sort_reexports(src, {"w10", "w2", "m"}), end="")
    from ._version import v  # noqa: E402
    from .m import Stage2, Stage10, clamp  # noqa: E402
    from .w2 import W2  # noqa: E402
    from .w10 import W10  # noqa: E402

    A statement ``ruff format`` wrapped, marker after the ``)``, comes back
    in the form jm writes, which ruff's isort writes too:

    >>> src = ("from .m import (\\n"
    ...        "    render_waveform_description,\\n"
    ...        "    gauss_hermite_quadrature,\\n"
    ...        "    interpolate_between_samples,\\n"
    ...        ")  # noqa: E402\\n")
    >>> print(sort_reexports(src, {"m"}), end="")
    from .m import (  # noqa: E402
        gauss_hermite_quadrature,
        interpolate_between_samples,
        render_waveform_description,
    )
    """
    from ._pyfmt import member_key, natural_key

    owned = set(owned)

    def _ours(pos: int) -> "re.Match[str] | None":
        m = _REEXPORT_RE.match(text, pos)
        return m if m and m.group("mod") in owned else None

    out: list[str] = []
    pos = 0
    while pos < len(text):
        m = _ours(pos)
        if not m:
            eol = text.find("\n", pos)
            eol = len(text) if eol < 0 else eol + 1
            out.append(text[pos:eol])
            pos = eol
            continue
        run = []
        while m:
            run.append((m.group("mod"), _reexport_names(m)))
            pos = m.end()
            # The next statement must start on the very next line: a blank
            # line or an author's line ends the run.
            m = _ours(pos + 1) if text.startswith("\n", pos) else None
        run.sort(key=lambda r: natural_key(r[0]))
        out.append(
            "\n".join(
                _fmt_from_import(mod, sorted(names, key=member_key))
                for mod, names in run
            )
        )
    return "".join(out)


def _fmt_from_import(
    module: str,
    names: list[str],
    indent: str = "",
    *,
    relative: bool = True,
    marker: str = _NOQA,
) -> str:
    """Render a ``from .<module> import ...`` re-export, at *indent*.

    One line while it fits the column target
    (:data:`_docstring.STUB_TARGET_WIDTH`); past it (gh-2514), ruff's
    parenthesised form: one name per line, a magic trailing comma, and the
    ``# noqa: E402`` after the ``(``. That is what ``ruff check --select I
    --fix`` writes, and both it and ``ruff format`` keep it at any line
    length, so a project's formatter has nothing to change and jm nothing
    to undo. Every line of a wrapped statement carries *indent* -- a
    platform-guarded re-export sits inside an ``if`` (gh-1463) -- and the
    width counts it. :data:`_REEXPORT_RE` reads both forms back.

    The same rule holds every import jm writes from the project's own
    package: a test's, a benchmark's or a PEP 723 app's ``from <pkg>.<mod>
    import <Class>`` passes *relative* false and no *marker* (gh-2514).

    >>> _fmt_from_import("m", ["A", "B"])
    'from .m import A, B  # noqa: E402'
    >>> print(_fmt_from_import("util", ["gauss_hermite_quadrature",
    ...                                 "interpolate_between_samples"]))
    from .util import (  # noqa: E402
        gauss_hermite_quadrature,
        interpolate_between_samples,
    )
    >>> _fmt_from_import("p.m", ["Fir"], relative=False, marker="")
    'from p.m import Fir'
    """
    source = f".{module}" if relative else module
    line = f"{indent}from {source} import {', '.join(names)}{marker}"
    if len(line) <= STUB_TARGET_WIDTH:
        return line
    body = "".join(f"{indent}    {n},\n" for n in names)
    return f"{indent}from {source} import ({marker}\n{body}{indent})"


def _parse_all_names(body: str) -> list[str]:
    """Names listed in an ``__all__ = [...]`` body (the text between the
    brackets, as captured by :data:`_ALL_RE`).

    Comments are stripped and quoting is normalised, so both ``"Nco"`` and
    ``'Nco'`` parse. Order is preserved and duplicates collapse.

    >>> _parse_all_names('"Nco", "Mixer"')
    ['Nco', 'Mixer']
    >>> _parse_all_names('')
    []
    """
    body = re.sub(r"#[^\n]*", "", body)
    out: list[str] = []
    for chunk in body.split(","):
        name = chunk.strip().strip("\"'")
        if name and name not in out:
            out.append(name)
    return out


def is_public(name: str) -> bool:
    """Whether *name* belongs in a package's ``__all__`` (gh-2607).

    ``__all__`` is a package's public list: what ``from pkg import *``
    binds, and what a documentation index or an API checker reads as the
    public surface. Python's convention is that a name starting with ``_``
    is private, so it is never in that list -- an object whose
    ``class_name`` is ``_SynthEngine``, a module function ``_sweep_ends``,
    a re-exported ``_helper``. Its ``from .<sub> import _SynthEngine`` line
    stays: the name is still importable by name, for tests and validators;
    only ``import *`` and the tools reading ``__all__`` stop seeing it.

    The one answer to the question: :func:`_fmt_all` asks it, and every
    writer of an ``__all__`` goes through :func:`_fmt_all`, or asks it
    before splicing a name into an ``__all__`` the author laid out.

    >>> is_public("SynthEngine"), is_public("_SynthEngine")
    (True, False)
    """
    return not name.startswith("_")


def _fmt_all(names: list[str], indent: str = "", op: str = "=") -> str:
    """Render an ``__all__`` assignment (``__all__ <op> [...]``) at *indent*.

    One line while it fits the column target; past it (gh-2514), one name
    per line with a magic trailing comma -- ``ruff format``'s own form, which
    it keeps at any line length. *op* ``+=`` is a platform guard's
    (gh-1463). A private name (:func:`is_public`) is left out, so no caller
    has to remember to filter (gh-2607).

    >>> _fmt_all(["A", "B"])
    '__all__ = ["A", "B"]'
    >>> _fmt_all(["A", "_Engine", "_helper"])
    '__all__ = ["A"]'
    >>> print(_fmt_all(["gauss_hermite_quadrature",
    ...                 "interpolate_between_samples",
    ...                 "render_waveform_description"], "    ", "+="))
        __all__ += [
            "gauss_hermite_quadrature",
            "interpolate_between_samples",
            "render_waveform_description",
        ]
    """
    names = [n for n in names if is_public(n)]
    head = f"{indent}__all__ {op} ["
    line = head + ", ".join(f'"{n}"' for n in names) + "]"
    if len(line) <= STUB_TARGET_WIDTH or not names:
        return line
    body = "".join(f'{indent}    "{n}",\n' for n in names)
    return f"{head}\n{body}{indent}]"


#: An ``__all__`` of nothing but double-quoted names, on one line or
#: wrapped -- the shape :func:`_fmt_all` writes, and so the only package
#: ``__all__`` jm re-emits; one with a comment or another spelling is the
#: author's to lay out.
_PLAIN_ALL_RE = re.compile(
    r'^__all__ = \[(\s*(?:"\w+"\s*,\s*)*(?:"\w+"\s*)?)\]$', re.MULTILINE
)


def wrap_all(text: str, add: "Iterable[str]" = ()) -> str:
    """*text* with its package ``__all__`` in jm's form, plus *add*.

    A package ``__init__.py`` is a merge target (gh-1181): ``jm object``
    splices a standalone object's name into an ``__all__`` that may be the
    author's. One in :data:`_PLAIN_ALL_RE`'s shape is re-emitted through
    :func:`_fmt_all` with *add* appended, so it wraps when it passes the
    column target (gh-2514); any other is left as written and *add* is the
    caller's to splice. Returns *text* unchanged when there is no plain
    ``__all__``.

    >>> wrap_all('__all__ = ["A"]\\n', ["B"])
    '__all__ = ["A", "B"]\\n'
    >>> wrap_all('__all__ = ["A"]  # mine\\n', ["B"])
    '__all__ = ["A"]  # mine\\n'
    """
    m = _PLAIN_ALL_RE.search(text)
    if not m:
        return text
    names = _parse_all_names(m.group(1))
    names += [n for n in add if n not in names]
    return text[: m.start()] + _fmt_all(names) + text[m.end() :]


def rewrap_comments(existing: str, rendered: str) -> str:
    """*existing* with each overlong comment line jm wraps, wrapped.

    gh-2514: a module ``__init__.py`` is a merge target, so jm's header
    comment, written once, stayed as an older jm wrote it: one line past 79
    columns for a long module name. A whole-line comment in *existing* is
    rewritten only when *rendered* -- jm's own render of the file -- holds
    exactly its wrapped form (:func:`_pyfmt.reflow_comment`). That is the
    proof the line is jm's; an author's comment, long or not, is never one,
    and is left as written.

    >>> line = "# m/__init__.py " + "word " * 14 + "end."
    >>> from just_makeit._pyfmt import reflow_comment
    >>> rendered = "\\n".join(reflow_comment(line)) + "\\nx = 1\\n"
    >>> rewrap_comments(line + "\\nx = 1\\n", rendered) == rendered
    True
    >>> mine = "# " + "mine " * 18 + "\\n"
    >>> rewrap_comments(mine, rendered) == mine
    True
    """
    from ._pyfmt import reflow_comment

    out = []
    for line in existing.split("\n"):
        wrapped = "\n".join(reflow_comment(line))
        if wrapped != line and f"{wrapped}\n" in rendered:
            line = wrapped
        out.append(line)
    return "\n".join(out)


def stale_reexports(cfg: dict, module: str) -> "list[str]":
    """The submodules whose re-export *module*'s ``__init__.py`` should
    lose (gh-2608).

    Those on jm's record of what it last rendered
    (:func:`_config.applied_reexports`) that nothing re-exports any more:
    not a current ``reexports`` key, not the module's own leaf, and not a
    package sibling's (:func:`package_siblings`), whose line is that
    module's to keep.

    >>> cfg = {"module": {"m": {"applied_reexports": ["cic", "keep"],
    ...                         "reexports": {"_cic": ["a"],
    ...                                       "keep": ["k"]}}}}
    >>> stale_reexports(cfg, "m")
    ['cic']
    """
    live = {
        C.module_paths(module).leaf,
        *C.module_reexports(cfg, module),
        *package_siblings(cfg, module),
    }
    return [s for s in C.applied_reexports(cfg, module) if s not in live]


def package_siblings(cfg: dict, module: str) -> list[str]:
    """Leaf names of the other modules whose Python artifacts share
    *module*'s package directory (gh-523).

    Two modules land in one package when one of them declares
    ``package = "<the other>"`` (doppler's ``wfm_reader`` into ``wfm``), so
    they merge into the *same* ``__init__.py``. Each is authoritative only for
    its own ``from .<leaf> import ...`` line; the returned leaves let
    :func:`_merge_module_init` recognise the neighbour's exports and leave them
    alone instead of pruning them out of ``__all__`` on every other apply.

    gh-2434: and the submodules each such neighbour re-exports from
    (``[module.X] reexports``), whose ``from .<sub> import ...`` line is that
    neighbour's too. Without them a module merged AFTER the one declaring
    the reexport pruned its names out of ``__all__``, so the file depended
    on module order: doppler's ``wfm`` lost ``Synth`` and the other
    ``compose`` names the moment `migrate-to-fragments` loaded ``wfm``
    before its package siblings.

    >>> cfg = {"module": {"a": {"reexports": {"helper": ["H"]}},
    ...                   "b": {"package": "a"}}}
    >>> package_siblings(cfg, "b")
    ['a', 'helper']
    """
    out_pkg = C.module_package_resolved(cfg, module)
    out: "list[str]" = []
    for other in C.modules(cfg):
        if other == module or C.module_package_resolved(cfg, other) != out_pkg:
            continue
        for leaf in (
            C.module_paths(other).leaf,
            *C.module_reexports(cfg, other),
        ):
            if leaf not in out:
                out.append(leaf)
    return out


def _leading_docstring(text: str) -> str:
    """The module docstring at the top of *text*, trailing blank lines included.

    The inverse of :func:`_merge_module_docstring`'s input: it reads back what
    that function (or the ``MODULE_INIT_PY_EMPTY`` template) wrote, so
    ``apply`` can carry a freshly rendered docstring onto the real file
    without re-deriving it from the manifest. Empty when there is none.

    >>> _leading_docstring('\"\"\"Filters.\"\"\"\\n\\nimport os\\n')
    '\"\"\"Filters.\"\"\"\\n\\n'
    >>> _leading_docstring('import os\\n')
    ''
    """
    try:
        tree = _ast.parse(text)
    except SyntaxError:
        return ""
    body = tree.body
    if not (
        body
        and isinstance(body[0], _ast.Expr)
        and isinstance(body[0].value, _ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return ""
    lines = text.splitlines(keepends=True)
    end = body[0].end_lineno or body[0].lineno
    while end < len(lines) and not lines[end].strip():
        end += 1
    return "".join(lines[:end])


def _merge_module_docstring(existing: str, docstring_py: str) -> str:
    """Put the manifest's module docstring at the top of an ``__init__.py``.

    gh-695. ``[module.X] doc`` reached this file only through the template,
    and the template is rendered **only when the file does not yet exist** —
    so a module that gained a ``doc`` after it was scaffolded kept its
    docstring-less shim forever, while the same string did reach the C
    extension's ``m_doc``. The result was the worst of both: `help()` on the
    inner ``pkg.mod.mod`` was documented and the public ``pkg.mod`` that
    everyone actually imports was not.

    Overwriting the file is not an option — it is a merge target that holds
    user-written wrapper classes — so the docstring is spliced in place.

    Two rules, both load-bearing:

    - **An empty *docstring_py* changes nothing.** Undeclared, this must not
      strip a docstring somebody wrote by hand; jm owns the string only when
      the manifest declares one.
    - **A declared doc replaces the existing leading docstring**, because the
      manifest is the source of truth for it (the same precedence ``m_doc``
      uses). Editing the prose in the manifest therefore updates the file on
      the next ``apply``, which is the whole point.

    Parsing is by :mod:`ast` rather than by regex so a docstring containing
    ``#``, quotes, or a blank line is located exactly. A file that does not
    parse (mid-edit, or hand-broken) is left alone rather than mangled.

    >>> src = '# m/__init__.py\\nfrom .m import A  # noqa: E402\\n'
    >>> print(_merge_module_docstring(src, '\"\"\"Filters.\"\"\"\\n\\n'))
    \"\"\"Filters.\"\"\"
    <BLANKLINE>
    # m/__init__.py
    from .m import A  # noqa: E402
    <BLANKLINE>

    An existing docstring is replaced, not duplicated -- so this is
    idempotent, which the manifest-drift gate requires:

    >>> once = _merge_module_docstring(src, '\"\"\"Filters.\"\"\"\\n\\n')
    >>> once == _merge_module_docstring(once, '\"\"\"Filters.\"\"\"\\n\\n')
    True

    With nothing declared, a hand-written docstring survives untouched:

    >>> hand = '\"\"\"Mine.\"\"\"\\n\\nfrom .m import A\\n'
    >>> _merge_module_docstring(hand, '') == hand
    True
    """
    if not docstring_py:
        return existing
    try:
        tree = _ast.parse(existing)
    except SyntaxError:
        return existing
    lines = existing.splitlines(keepends=True)
    body = tree.body
    if (
        body
        and isinstance(body[0], _ast.Expr)
        and isinstance(body[0].value, _ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        # Drop the old docstring and any blank lines padding it, so replacing
        # it does not accumulate a blank line per apply.
        end = body[0].end_lineno or body[0].lineno
        while end < len(lines) and not lines[end].strip():
            end += 1
        rest = "".join(lines[end:])
    else:
        rest = existing
    return docstring_py + rest


def _merge_module_init(
    existing: str,
    module: str,
    all_exports: list[str],
    reexports: dict[str, list[str]] | None = None,
    siblings: list[str] | None = None,
    platforms: "dict[str, tuple[str, ...] | None] | None" = None,
    stale: "Iterable[str]" = (),
) -> str:
    """Merge new exports into an existing __init__.py without destroying content.

    Updates the ``from .<module> import ...`` line and ``__all__`` list to
    include any newly added type/function names, leaving wrapper classes,
    docstrings, and all other user content intact.

    *reexports* (``{submodule: [name, ...]}``, from the manifest) additionally
    emits a ``from .<submodule> import ...`` line per sibling and appends those
    names to ``__all__`` — so symbols re-exported from a hand-written
    ``no_generate`` sibling regenerate cleanly instead of being clobbered.
    Output is single-line canonical, matching jm's existing ``__init__.py``
    glue, so adding the key never reflows a project's other modules.

    *stale* (gh-2608) are submodules jm's record says it last re-exported
    from and the manifest no longer declares (:func:`stale_reexports`);
    their statements are dropped (:func:`drop_reexports`).

    *platforms* (gh-1463, from :func:`_modplatforms.init_platforms`) maps each
    owned leaf to the platforms its module is built on; the merge below runs
    unaware of it, and :func:`_modplatforms.guard_init` then moves each
    restricted leaf's import and names into a platform-guarded block.

    >>> src = ('# dsp/__init__.py\\n'
    ...        'from .dsp import Nco  # noqa: E402\\n'
    ...        '__all__ = ["Nco"]\\n')
    >>> print(_merge_module_init(src, 'dsp', ['Nco', 'Mixer']))
    # dsp/__init__.py
    from .dsp import Mixer, Nco  # noqa: E402
    __all__ = ["Nco", "Mixer"]
    <BLANKLINE>

    A fresh module has only ``__all__`` and no import line yet; the import
    line is inserted ahead of it:

    >>> print(_merge_module_init('__all__ = []\\n', 'dsp', ['Nco']))
    from .dsp import Nco  # noqa: E402
    <BLANKLINE>
    __all__ = ["Nco"]
    <BLANKLINE>

    A formatter may reflow an import into a parenthesized multi-line block;
    the merge writes it back in jm's form, which is one line while it fits
    the column target and ruff's wrapped form past it (gh-2514):

    >>> src = ('from .dsp import (  # noqa: E402\\n'
    ...        '    Ema,\\n'
    ...        '    Iad,\\n'
    ...        ')\\n'
    ...        '__all__ = ["Ema", "Iad"]\\n')
    >>> print(_merge_module_init(src, 'dsp', ['Ema', 'Iad', 'Nco']))
    from .dsp import Ema, Iad, Nco  # noqa: E402
    __all__ = ["Ema", "Iad", "Nco"]
    <BLANKLINE>

    A module left with no export loses its import line, back to the fresh
    scaffold's shape (gh-2516):

    >>> src = ('del _os\\n\\nfrom .dsp import Nco  # noqa: E402\\n\\n'
    ...        '__all__ = ["Nco"]\\n')
    >>> print(_merge_module_init(src, 'dsp', []))
    del _os
    <BLANKLINE>
    __all__ = []
    <BLANKLINE>
    """
    import_pat = _import_re(module)
    # gh-2608: first, the import of a reexport jm rendered and the manifest
    # has since renamed or removed -- at column 0, and its platform guard
    # (gh-1463), which `guard_init` removes for a leaf mapped to None.
    stale = list(stale)
    existing = drop_reexports(existing, stale)
    platforms = {**{s: None for s in stale}, **(platforms or {})}
    # gh-2571: the submodules whose re-export lines are jm's to sort -- this
    # module's, its declared reexports and its package siblings'.
    owned = {module, *(reexports or {}), *(siblings or [])}

    m = import_pat.search(existing)
    existing_names = _parse_import_names(m.group(0)) if m else []

    # Authoritative: the module's own import line holds exactly its current
    # C-extension exports (`__all__` order; the import line is put in isort
    # order on the way out, gh-2571). Keep surviving names in order, drop
    # any the manifest no longer declares (gh-329: a removed object must not
    # linger as a stale `from .<module> import Old` → ImportError at runtime),
    # then append newly added names.
    export_set = set(all_exports)
    merged: list[str] = [n for n in existing_names if n in export_set]
    seen = set(merged)
    # gh-523: names bound by a *sibling* module's own import line in this same
    # package (`package = "..."` puts two modules in one __init__.py). They are
    # that module's to manage, so they must survive this one's `__all__`
    # rewrite — otherwise the two prune each other on alternate applies and the
    # file never converges.
    protected: set[str] = set()
    for sib in siblings or []:
        sm = _import_re(sib).search(existing)
        if sm:
            protected |= set(_parse_import_names(sm.group(0)))
    for name in all_exports:
        if name not in seen:
            merged.append(name)
            seen.add(name)

    # Reexports from sibling submodules: merge declared names with any already
    # present in that submodule's import line, in declaration order.
    reexport_lines: dict[str, str] = {}
    reexport_names: list[str] = []
    for sub, names in (reexports or {}).items():
        sm = _import_re(sub).search(existing)
        existing_sub = _parse_import_names(sm.group(0)) if sm else []
        # Authoritative within the sub too (gh-329): drop names the manifest
        # dropped from this reexport, keep surviving order, append the rest.
        # gh-2376: unless the sub is a package SIBLING module, which owns its
        # own line and prunes it itself: there the reexport only adds, or the
        # two writers cut each other's names (a sibling's published enums).
        declared = set(names)
        owned_elsewhere = sub in (siblings or [])
        sub_names = [
            n for n in existing_sub if owned_elsewhere or n in declared
        ]
        sub_seen = set(sub_names)
        for n in names:
            if n not in sub_seen:
                sub_names.append(n)
                sub_seen.add(n)
        if not sub_names:
            continue
        reexport_lines[sub] = _fmt_from_import(sub, sub_names)
        for n in sub_names:
            if n not in reexport_names:
                reexport_names.append(n)

    all_names = merged + [n for n in reexport_names if n not in seen]
    if not all_names and not m:
        return _modplatforms.guard_init(
            sort_reexports(existing, owned), platforms or {}
        )

    result = existing
    if m and not merged:
        # gh-2516: the module's last export is gone -- its last object
        # removed, or the last view another module registered here. The
        # line is jm's own (the one statement this merge always owned), and
        # left in place it imports a name the extension no longer has:
        # gh-329's ImportError, in the one case the prune above cannot
        # express, since an import line of no names is a SyntaxError.
        result = result[: m.start()] + result[m.end() :].lstrip("\n")

    # 1. Upsert the module's own import line.
    if merged:
        new_import = _fmt_from_import(module, merged)
        if m:
            result = import_pat.sub(lambda _: new_import, result, count=1)
        elif _ALL_RE.search(result):
            result = _ALL_RE.sub(
                lambda am: f"{new_import}\n\n{am.group(0)}", result, count=1
            )
        else:
            result = result.rstrip("\n") + f"\n\n{new_import}\n"

    # 2. Upsert each reexport import line, after the module's own import.
    for sub, line in reexport_lines.items():
        sub_pat = _import_re(sub)
        if sub_pat.search(result):
            result = sub_pat.sub(lambda _: line, result, count=1)
        else:
            anchor = import_pat.search(result) if merged else None
            if anchor:
                result = (
                    result[: anchor.end()]
                    + "\n"
                    + line
                    + (result[anchor.end() :])
                )
            elif _ALL_RE.search(result):
                result = _ALL_RE.sub(
                    lambda am: f"{line}\n\n{am.group(0)}", result, count=1
                )
            else:
                result = result.rstrip("\n") + f"\n{line}\n"

    # gh-342: deliberately NO whole-line sweep here. A `from .<sub> import …`
    # line whose submodule is no longer in the manifest cannot be told from
    # a hand-written import by its text -- the noqa glue marker is not
    # jm-exclusive (doppler hand-writes it), and jm's exact shape is one an
    # author writes too. The one statement of a dropped reexport that IS
    # removed is one jm's own record proves it rendered (*stale*, gh-2608,
    # dropped at the top); a line from before that record is left for the
    # user to delete, once.

    # 3. Upsert __all__ (module exports followed by reexported names). gh-523:
    # a sibling module sharing this package keeps its own entries, in their
    # existing positions, so the two modules converge instead of taking turns
    # deleting each other. Everything else is still authoritative — a name the
    # manifest dropped goes (gh-329).
    am = _ALL_RE.search(result)
    keep_set = set(all_names) | protected
    ordered = (
        [n for n in _parse_all_names(am.group(1)) if n in keep_set]
        if am
        else []
    )
    new_all = _fmt_all(ordered + [n for n in all_names if n not in ordered])
    if am:
        result = _ALL_RE.sub(lambda _: new_all, result, count=1)
    else:
        result = result.rstrip("\n") + f"\n{new_all}\n"
    # gh-2571: the import lines in isort order. `__all__` keeps the order
    # above, which ruff's `I` does not read.
    return _modplatforms.guard_init(
        sort_reexports(result, owned), platforms or {}
    )


_NORMALIZE_WS_RE = re.compile(r"\s+")


def _extract_c_function_bodies(
    source: str, require_static: bool = True
) -> dict[str, str]:
    """Extract function bodies from C source.

    A pure function of its arguments, so it is answered once per text
    (gh-2949): `apply`'s fragment reconcile asks it of one fragment for
    every member, and the scan (`_scan_function_bodies`) is a Python loop
    over each character -- a command over a large module spent most of its
    time there. The
    caller gets its own dict, so mutating it cannot reach the next caller.

    Returns ``{function_name: full_function_text}`` for every
    ``static <returntype>\\n<name>(`` function in *source* (or, with
    ``require_static=False``, every ``<returntype>\\n<name>(`` function,
    static or not — used to preserve hand-written bodies in a sacred
    ``_core.c``/``_core.h``, whose public API functions carry no ``static``
    keyword). Covers ``static PyObject *`` method wrappers and ``static int``
    init/traverse functions so that hand-patches to any generated function
    survive regeneration of module_ext.c.

    Uses brace-counting rather than a regex for the body so that nested
    braces and parentheses inside parameter lists (e.g. ``Py_UNUSED(...)``)
    are handled correctly. The "type on its own line, name( on the next"
    house style (this project's clang-format convention) means single-line
    signatures — the generated dispatch loops (``*_steps``) and macro
    invocations — never match, so pure boilerplate is naturally excluded
    without an explicit deny-list.

    gh-770: the gap between the name and ``(`` is optional whitespace, not
    nothing. GNU style — which is what ``BasedOnStyle: GNU`` gives, and what
    every downstream that runs clang-format over jm's C ends up with — sets
    ``SpaceBeforeParens: Always`` and writes ``name (args)``. Anchoring on
    ``name(`` made this function return ``{}`` for such a file, and an empty
    extraction is not inert: :func:`_restore_c_function_bodies` then has
    nothing to restore and the caller writes the fresh render over every
    hand-patched body in the fragment. Silent, total, and only visible once
    the code is already gone.
    """
    key = (source, require_static)
    if key not in _FUNCTION_BODIES:
        _FUNCTION_BODIES[key] = _scan_function_bodies(source, require_static)
    return dict(_FUNCTION_BODIES[key])


#: `_extract_c_function_bodies`'s answers, keyed by the text itself and the
#: flag -- never by a path or an object's identity, so a file rewritten in
#: place is a different key (gh-2949). For one command: `run_cli` empties
#: it between commands, and a process is one command. Bounded for a process
#: that is not (a pytest worker calling this directly): 128 texts, each a
#: fragment or header of tens of KB, is a few MB at most, and a command's
#: repeated questions are about the text it has just made, which is never
#: the one evicted.
_FUNCTION_BODIES: "dict[tuple[str, bool], tuple[tuple[str, str], ...]]" = (
    per_process(Bounded(128))
)


def _scan_function_bodies(
    source: str, require_static: bool
) -> "tuple[tuple[str, str], ...]":
    """`_extract_c_function_bodies`'s answer, uncached, as ``(name, text)``
    pairs in source order."""
    # Match "[static ]<return-type>\n<name>[ ](" for any return type.
    # [^\n]+ stops at the newline so struct/array definitions (which have
    # no "(" after the identifier) are not captured. Only spaces and tabs
    # are allowed before the "(" — a newline there would let the scan walk
    # into an unrelated construct.
    prefix = r"static " if require_static else r"(?:static )?"
    header_pat = re.compile(prefix + r"[^\n]+\n(\w+)[ \t]*\(")
    result: dict[str, str] = {}
    for hm in header_pat.finditer(source):
        fn_name = hm.group(1)
        start = hm.start()
        # Scan forward from the match to find the opening '{' of the body.
        i = hm.end()
        # Skip past the parameter list (balanced parens from the '(' we just
        # passed — but header_pat consumed the '(' so depth starts at 1).
        depth = 1
        while i < len(source) and depth:
            if source[i] == "(":
                depth += 1
            elif source[i] == ")":
                depth -= 1
            i += 1
        # Now scan for the opening '{', bailing out on a bare ';' first —
        # a forward-declared prototype (only possible when require_static
        # is False; _core.h declares create/destroy/reset/getters/setters
        # ahead of their definitions) has no body, and without this guard
        # the scan would run past it into an unrelated function's braces.
        while i < len(source) and source[i] not in "{;":
            i += 1
        if i >= len(source) or source[i] == ";":
            continue
        brace_start = i
        # Collect the full body using balanced brace counting.
        depth = 0
        end = brace_start
        while end < len(source):
            if source[end] == "{":
                depth += 1
            elif source[end] == "}":
                depth -= 1
                if depth == 0:
                    end += 1
                    break
            end += 1
        result[fn_name] = source[start:end]
    return tuple(result.items())


def _restore_c_function_bodies(
    new_source: str,
    preserved: dict[str, str],
    require_static: bool = True,
    force_regen: "tuple[str, ...]" = (),
) -> str:
    """Replace stub implementations in *new_source* with *preserved* bodies.

    Only replaces functions that already existed in the old source AND still
    exist in the newly generated source.  New functions (first-time stubs) are
    left unchanged, so fresh scaffolded methods get their TODO stubs.

    ``require_static`` mirrors :func:`_extract_c_function_bodies` — pass
    False when *new_source* is a sacred ``_core.c``/``_core.h`` whose public
    functions carry no ``static`` keyword.

    Buffer-lifecycle functions (_dealloc, _init) are always regenerated from
    the template so that newly added variable_output free() and malloc() calls
    are never silently dropped when the old fragment has no buffers yet.

    The stream generator's glue (gh-203: ``*StreamIter_next``, ``_stream``,
    ``_getiter``, ``_make_iter``, and the ``*StreamIter_dealloc``) is likewise
    always regenerated — it is pure generated code that must track the manifest
    (e.g. the producer method name), never a hand-edited body. Without this, a
    fragment frozen at first generation keeps a stale producer when an object
    becomes streamable or gains a variable_output method. The ``_stream`` /
    ``_getiter`` / ``_make_iter`` wrappers are only treated as stream glue when
    the fragment actually carries a ``StreamIter`` type, so a hypothetical
    user method literally named ``stream`` on a non-streamable object keeps its
    hand-written body.

    *force_regen* names further functions to regenerate rather than preserve.
    gh-541 uses it for the teardown wrappers of an object that declares
    ``[<obj>.destroy]``: whether ``__exit__`` propagates a failed close is
    manifest-derived, and a fragment frozen before the declaration would keep
    the swallowing body — silently, which is the precise bug the declaration
    exists to remove. Applied only to declaring objects, so a fragment whose
    object has no destroy table is preserved exactly as before.
    """
    _INFRA_SUFFIXES = ("_dealloc", "_init")
    _has_stream = any("StreamIter" in n for n in preserved)
    for fn_name, old_body in preserved.items():
        if fn_name in force_regen:
            continue
        if _is_stream_glue(fn_name, _has_stream):
            continue
        if fn_name.endswith(_INFRA_SUFFIXES):
            continue
        # Locate the function in new_source using the same brace-counting
        # approach (handles Py_UNUSED and other nested-paren params).
        prefix = r"static " if require_static else r"(?:static )?"
        header_pat = re.compile(
            prefix + r"[^\n]+\n" + re.escape(fn_name) + r"[ \t]*\("
        )
        hm = header_pat.search(new_source)
        if not hm:
            continue
        start = hm.start()
        i = hm.end()
        depth = 1
        while i < len(new_source) and depth:
            if new_source[i] == "(":
                depth += 1
            elif new_source[i] == ")":
                depth -= 1
            i += 1
        # Bail on a bare ';' (forward-declared prototype) before scanning
        # for '{' — see the matching guard in _extract_c_function_bodies.
        while i < len(new_source) and new_source[i] not in "{;":
            i += 1
        if i >= len(new_source) or new_source[i] == ";":
            continue
        # gh-267: bail if the signature itself changed (e.g. `jm add`/
        # `jm remove --state` growing or shrinking a lifecycle function's
        # parameter list). Splicing an old body under a new signature either
        # fails to compile or silently skips initializing new parameters —
        # worse than just keeping the freshly regenerated body. Only reached
        # when require_static=False; ext.c wrapper signatures are fixed
        # CPython boilerplate that never varies across a regeneration.
        # gh-770: compared with ALL whitespace removed, not collapsed to
        # single spaces. The two sides routinely differ only in layout — the
        # fragment on disk has been through the project's formatter, the
        # fresh render has not — and `PyObject *\nFir_step (FirObject *self)`
        # vs `PyObject *\nFir_step(FirObject *self)` is the same signature
        # written twice. Collapsing to " " kept that space and read as a
        # changed signature, so the restore was skipped and the hand-written
        # body dropped. Removing whitespace outright can only conflate
        # spellings that are not both valid C.
        old_sig = _NORMALIZE_WS_RE.sub("", old_body[: old_body.index("{")])
        new_sig = _NORMALIZE_WS_RE.sub("", new_source[start:i])
        if old_sig != new_sig:
            continue
        depth = 0
        end = i
        while end < len(new_source):
            if new_source[end] == "{":
                depth += 1
            elif new_source[end] == "}":
                depth -= 1
                if depth == 0:
                    end += 1
                    break
            end += 1
        new_source = new_source[:start] + old_body + new_source[end:]
    return new_source


_STREAM_SUFFIXES = ("_stream", "_getiter", "_make_iter")


def _is_stream_glue(name: str, has_stream: bool) -> bool:
    """Whether function *name* is the stream generator's glue (gh-203).

    The iterator type's own functions (``*StreamIter_*``), and -- only in a
    fragment that carries a ``StreamIter`` type, *has_stream* -- the
    ``_stream`` / ``_getiter`` / ``_make_iter`` wrappers, so a user method
    literally named ``stream`` elsewhere keeps its body. It is pure
    generated code tracking the manifest (the producer method), so it is
    jm's: `_restore_c_function_bodies` never restores it, and
    `jm_owned_functions` lists it, so `jm apply` and every verb refresh it
    in a kept fragment (gh-2918).

    >>> _is_stream_glue("ODecimStreamIter_next", False)
    True
    >>> _is_stream_glue("Decim_getiter", True), _is_stream_glue("O_stream", False)
    (True, False)
    """
    return "StreamIter" in name or (
        has_stream and name.endswith(_STREAM_SUFFIXES)
    )


def replace_functions(text: str, bodies: "dict[str, str]") -> str:
    r"""Replace each named function in *text* with its body in *bodies*.

    The in-place peer of :func:`_restore_c_function_bodies`, for a writer
    whose base is the author's file rather than a fresh render (gh-2918):
    nothing is skipped by suffix, and each function is found by name in
    *text* and replaced exactly once, so a body that appears twice is never
    spliced by a guess. A name *text* does not define is left alone.

    >>> src = "static int\nf(void)\n{\n    return 1;\n}\n"
    >>> new = "static int\nf(void)\n{\n    return 2;\n}"
    >>> replace_functions(src, {"f": new}) == new + "\n"
    True
    """
    have = _extract_c_function_bodies(text)
    for name, body in bodies.items():
        old = have.get(name)
        if old is None or old == body:
            continue
        assert text.count(old) == 1, name
        text = text.replace(old, body, 1)
    return text


def _view_frag_id(view: dict) -> str:
    """Fragment id for a view's per-type section file (gh-504).

    Distinct from the parent's ``component`` so the view's fragment
    (``<module>_ext_<frag_id>.c``) does not overwrite the parent's. Derived
    from the lowercased class_name, which is already validated unique within
    the module by the view generator. The derivation is
    :func:`_config.view_frag_id`'s, so `load` can refuse two members of
    one id (gh-1983).
    """
    return C.view_frag_id(view)


def module_fragments(cfg: dict, module: str) -> "list[tuple[str, str]]":
    """Every ``(object, frag_id)`` whose fragment *module*'s aggregator
    includes: its objects', then the views it registers (gh-2516).

    The fragment is ``<cname>_ext_<frag_id>.c`` in *module*'s source
    directory. *object* is the fragment's owner in the manifest -- the
    object itself, or a view's parent, whose ``fragment`` key governs the
    view's fragment too (gh-1448). A view over another module's object is
    listed under the module that registers it, never its parent's
    (`_config.view_module`); every reader that enumerates fragments asks
    this, so none can look for a view's file in the wrong directory.
    """
    return [(o, o) for o in C.module_objects(cfg, module)] + [
        (parent, _view_frag_id(v)) for parent, v in C.module_views(cfg, module)
    ]


def orphan_fragments(root: Path, cfg: dict) -> "list[str]":
    """Binding fragments on disk that no member owns and nothing compiles.

    gh-1983. A module object's or view's fragment
    (``<cname>_ext_<frag_id>.c``) is sacred, so `apply` never deletes one.
    `jm remove` does, since gh-2516, but a project whose member went by an
    older jm -- or by a hand edit of the manifest -- still carries it. Its
    aggregator no longer includes it, so nothing fails until a member of
    the same name is added again: the new aggregator then includes the
    stale fragment, whose calls name the old member's C. `status --check`
    called that tree clean twice over.

    A file counts when its name is a fragment's, its id is none of
    :func:`module_fragments`' for that module, it is no hook
    (``_extrahook.HOOK_SUFFIXES``), and no C file beside it includes it:
    an author's own ``<cname>_ext_helpers.c`` wired from a hook is
    compiled, so it is not reported. Each project-relative, sorted.
    """
    from ._extrahook import HOOK_SUFFIXES, _includes

    out: "list[str]" = []
    for mod in C.modules(cfg):
        cname = C.module_paths(mod).cname
        d = INC.src_path(root, cname, cfg)
        if not d.is_dir():
            continue
        owned = {
            INC.fragment_name(cname, fid)
            for _o, fid in module_fragments(cfg, mod)
        }
        texts = {
            p.name: p.read_text(encoding="utf-8", errors="replace")
            for p in d.glob("*.c")
            if p.is_file()
        }
        for f in sorted(d.glob(f"{cname}_ext_*.c")):
            if f.name in owned or f.name.endswith(HOOK_SUFFIXES):
                continue
            if any(
                _includes(text, f.name)
                for name, text in texts.items()
                if name != f.name
            ):
                continue
            out.append(f.relative_to(root).as_posix())
    return out


def refuse_stale_fragment(
    root: Path,
    cfg: dict,
    module: str,
    frag_id: str,
    what: str,
    creating: str = "",
) -> None:
    """Refuse to add *what* to *module* over a fragment already on disk.

    gh-1983: the new member's fragment is ``<cname>_ext_<frag_id>.c``, and
    one a member of that name left there is sacred, so the add would keep
    it -- and its calls into the old member's C -- instead of rendering the
    new one. jm creates a component only where it can show the files are
    its own (gh-2459, :func:`_incpath.refuse_occupied`), so the add is
    refused, naming the file. `status` reports the same file as an orphan
    (:func:`orphan_fragments`).
    """
    from ._extrahook import HOOK_SUFFIXES

    cname = C.module_paths(module).cname
    frag = INC.src_path(root, cname, cfg) / INC.fragment_name(cname, frag_id)
    # Stale only as :func:`orphan_fragments` reads it: a file no OTHER
    # member owns, and no hook's name. *creating* is the object being
    # added, which *cfg* already lists; a view is checked before it is
    # recorded, and one named for its parent shares the parent's id.
    owned = {
        INC.fragment_name(cname, fid)
        for o, fid in module_fragments(cfg, module)
        if o != creating
    }
    if (
        frag.is_file()
        and frag.name not in owned
        and not frag.name.endswith(HOOK_SUFFIXES)
    ):
        C._refuse(
            [
                f"{what} binds through "
                f"{frag.relative_to(root).as_posix()}, which is already on"
                " disk: a fragment an earlier member of that name left, and"
                " jm keeps a fragment it finds, so the new member would call"
                " the old one's C. Delete the file (or move it aside) and run"
                " the command again (gh-1983)"
            ]
        )


def fragment_destroy_ctx(
    cfg: dict,
    obj: str,
    ctx: dict,
    *,
    lends: bool,
    releases: "bool | None" = None,
) -> "dict[str, str]":
    """A module fragment's destructor slots, for one lending status.

    One call for the three renders that must agree on it: a module
    object's fragment, each of its views' (which share the parent's
    destructor contract, gh-541), and `jm_owned_functions`, which renders
    the same teardown with the OTHER lending status to recognise a body jm
    wrote before the object started or stopped lending views (gh-2187). A
    second copy of these arguments there could recognise a teardown this
    render never wrote.

    Parameters
    ----------
    cfg : dict
        The project manifest.
    obj : str
        The object the fragment wraps: a view's parent, for a view.
    ctx : dict
        The fragment's component context; ``component``, ``ComponentW`` and
        ``csym`` are read from it.
    lends : bool
        Whether the teardown parks the state for ``tp_dealloc`` rather than
        freeing it (`_borrow.lends`).
    releases : bool, optional
        Whether a method releases the GIL, so the teardown waits for it
        (gh-2272). Derived from the manifest when omitted; passed only to
        render the other status.

    Returns
    -------
    dict of str to str
        `_context.make_destroy_ctx`'s slots.
    """
    return Ctx.make_destroy_ctx(
        ctx["component"],
        ctx["ComponentW"],
        C.destroy_spec(cfg, obj),
        C.methods(cfg, obj),
        # gh-2408 follow-on: the class this fragment binds, which for a view
        # is the VIEW's -- `C.class_name(cfg, obj)` is the parent's, so a
        # view's runtime `__enter__` / `__exit__` prose named the parent
        # while its stub named the view.
        class_name=ctx["Component"],
        # gh-1323: so the destructor is the counterpart of whatever
        # `create_fn` names, not always `<comp>_destroy`. gh-1326: the
        # module path dropped it, so it derived nothing here even though
        # the resolver was right.
        create_fn=C.object_create_fn(cfg, obj) or "",
        csym=ctx["csym"],
        lends=lends,
        releases=releases,
        properties=C.properties(cfg, obj),
    )


def _make_view_ctx(
    root: Path,
    cfg: dict,
    module: str,
    pkg: str,
    obj: str,
    view: dict,
    doc_blocks: dict,
) -> dict:
    """Build the render ctx for a view (gh-504): a second class over *obj*'s core.

    The ctx reuses the parent object's ``component`` (so it shares
    ``<component>_state_t``, the core ``#include`` and ``_destroy``/``_reset``)
    but overrides ``class_name`` and ``create_fn``, so it registers a distinct
    PyTypeObject built from a different constructor. Its property surface is the
    parent's minus ``exclude_properties``, and its methods the parent's minus
    ``exclude_methods``. It
    carries no warnings/errors/stream. A distinct ``frag_id`` keeps its fragment
    file separate from the parent's.
    """
    state_vars = C.state_vars(cfg, obj)
    arg_type_ = C.arg_type(cfg, obj)
    return_type_ = C.return_type(cfg, obj)
    excluded = C.view_exclude_properties(view)
    excluded_methods = C.view_exclude_methods(view)
    # gh-2498: a member whose doc the view overrides is documented by the
    # view's text alone -- the stub's `view_overlay` reads the same map.
    doc_blocks = S.view_doc_blocks(cfg, obj, view, doc_blocks)
    ctx = _make_object_ctx(
        obj,
        module,
        pkg,
        C.project_version(cfg),
        state_vars,
        arg_type_,
        return_type_,
        perf=C.is_perf(cfg),
        no_step=C.is_no_step(cfg, obj),
        no_reset=C.is_no_reset(cfg, obj),
        # gh-1882: a view shares its parent's reset().
        reset_impl=bool(Ctx.declared_reset_impl(cfg, obj)),
        mutable=C.is_mutable(cfg, obj),
        step_delegates=C.step_delegates(cfg, obj),
        # gh-3005: what shapes the constructor, as `_view.ctors_of`, which
        # declares it, reads it too.
        **C.view_ctor_inputs(cfg, obj, view),
        # gh-2401: the parent's snippet while the view inherits its parse,
        # else the view's own.
        init_post_parse_impl=C.view_init_post_parse(cfg, obj, view),
        class_name=view["class_name"],
        opaque_fields=C.opaque_fields(cfg, obj),
        opaque_state=C.is_opaque_state(cfg, obj),
        controllable=C.controllable_state_vars(cfg, obj),
        doc_blocks=doc_blocks,
        block_sizes=C.project_bench_block_sizes(cfg),
        owner=cfg,
        str_hints=C.state_str_hints(cfg, obj),  # gh-1761
    )
    # gh-504: a view's surface is the parent's, minus excludes, with its OWN
    # members merged over by name — an own entry OVERRIDES a parent one of the
    # same name (e.g. a different doc), a new name ADDS. So a view is not just a
    # subset of the parent (the doppler Acquisition/BurstAcquisition case: burst
    # adds `reps`, overrides `doppler_bins`'s doc).
    own_methods = C.resolved_view_methods(cfg, obj, view)  # gh-2498
    own_method_names = {m["name"] for m in own_methods}
    merged_methods = [
        m
        for m in C.methods(cfg, obj)
        if m["name"] not in excluded_methods
        and m["name"] not in own_method_names
    ] + own_methods
    own_props = C.view_properties(view)
    own_prop_names = {p["name"] for p in own_props}
    merged_props = [
        p
        for p in C.properties(cfg, obj)
        if p["name"] not in excluded and p["name"] not in own_prop_names
    ] + own_props
    # gh-1951: over the view's surface, which may name a built-in its parent
    # does not; the view's stub reads the same answer.
    _view_owned = builtin_owned_members(root, cfg, obj, ctx, merged_methods)
    cfg.setdefault(obj, {}).setdefault("_view_owned", {})[
        view["class_name"]
    ] = _view_owned
    # gh-994: read before make_methods_ctx blanks the slots it compares
    # against, applied after — the same order _glue.component_ctx uses.
    # gh-1951: a built-in the parent's method replaced stays replaced when
    # the view overrides that method with its own C function.
    _override_slots = overridden_builtin_slots(
        ctx["component"],
        [m for m in C.methods(cfg, obj) if m["name"] not in excluded_methods]
        + own_methods,
        ctx,
    )
    ctx.update(
        Ctx.make_methods_ctx(
            ctx["component"],
            ctx["Component"],
            merged_methods,
            pkg=pkg,
            module_dir=ctx["module_dir"],
            py_create_args=ctx.get("py_create_args", ""),
            no_state=C.is_no_state(cfg, obj),
            serializable=C.is_serializable(cfg, obj),
            doc_blocks=doc_blocks,
            codecs=C.codecs(cfg),
            builtin_members=_view_owned,
            enums=C.enums(cfg),  # gh-1021
            records=C.record_scope(cfg, obj),  # gh-1405, gh-2889
            properties=C.properties(cfg, obj),  # gh-1426
            csym=ctx["csym"],
            set_state_status_errors=C.set_state_status_errors(cfg, obj),
        )
    )
    for _slot in unowned_slots(_override_slots, _view_owned):
        ctx[_slot] = ""
    # gh-1021: every [[enum]] this type indexes, emitted ONCE above the three
    # C slots that reference them (a method parameter's lookup lands in
    # `extra_methods_c`, a property getter's in `getset_def`).
    ctx.update(
        Ctx.make_enum_tables_ctx(
            ctx["component"],
            ctx["Component"],
            merged_methods,
            merged_props,
            enums=C.enums(cfg),
        )
    )
    ctx.update(
        Ctx.make_properties_ctx(
            ctx["component"],
            ctx["Component"],
            merged_props,
            frozenset(n for n, _, _ in state_vars),
            doc_blocks=doc_blocks,
            enums=C.enums(cfg),  # gh-519
            codecs=C.codecs(cfg),  # gh-554
            csym=ctx["csym"],
        )
    )
    # gh-509: a view declares its OWN warnings ([[<obj>.views.warnings]]) —
    # its underpowered PyErr_WarnEx guards a bool field on the shared state
    # struct, exactly as the parent's would. stream remains the parent's
    # concern (an empty ctx keeps those COMPONENT_TYPE_SECTION slots blank).
    ctx.update(
        Ctx.make_warnings_ctx(
            ctx["component"], ctx["Component"], C.view_warnings(view)
        )
    )
    # gh-580: errors go the OTHER way from warnings — a view INHERITS the
    # parent's create_error unless it declares its own. A view and its parent
    # build the same object through different constructors, so the parent's
    # translation is right for both; passing "" here (as this did until
    # gh-580) meant the flavor with the most ways to be given a bad argument
    # was the only one that could not report them, falling back to the blanket
    # MemoryError gh-482 exists to replace.
    ctx.update(
        Ctx.make_errors_ctx(
            ctx["component"],
            C.view_create_error(cfg, obj, view),
            C.view_create_error_message(cfg, obj, view),
            create_fn=view["create_fn"],
            csym=ctx["csym"],
            why=C.view_create_why(view),  # gh-2552
        )
    )
    # gh-541: a view is a second Python type over the SAME core, so it shares
    # the parent's destructor contract — a view whose __exit__ swallowed a
    # failure the parent's reports would be the original bug wearing a
    # different class name.
    ctx.update(
        fragment_destroy_ctx(cfg, obj, ctx, lends=_borrow.lends(cfg, obj))
    )
    ctx.update(
        Ctx.make_stream_ctx(
            ctx["component"],
            ctx["Component"],
            ctx["ComponentW"],
            streamable=False,
            async_stream=False,
            methods=C.methods(cfg, obj),
            arg_type=arg_type_,
            return_type=return_type_,
            default_block=C.stream_block_default(cfg, obj),
        )
    )
    # gh-1160: a view's runtime docstring, derived from its OWN `create_fn`'s
    # header Doxygen — the same machinery, and the same precedence (manifest
    # `doc` > header @brief), that `_glue.component_ctx` uses for the parent.
    #
    # This used to be `view.get("doc") or "<Component> type."`: the manifest
    # value if there was one, a five-word placeholder otherwise, and the
    # header never consulted. The `.pyi` beside it has derived the full block
    # from `create_fn` since gh-504, so a view whose constructor carried a
    # `@brief`, `@param`s and a `@code` example got a rich stub docstring and
    # `.tp_doc = "Deinterleaver type.\n"` at runtime — exactly the two-faces
    # disagreement gh-642 exists to prevent, one level down.
    #
    # `class_runtime_doc` is `class_docstring_block` with the stub-only parts
    # stripped, so both faces are the same text by construction rather than by
    # two generators agreeing. Falls back to the old placeholder only when
    # nothing is authored, so a view that declares neither is byte-unchanged.
    # Gated on "is anything authored", exactly as `_glue.component_ctx` gates
    # the parent's. `class_runtime_doc` ALWAYS returns a block -- the generic
    # summary plus generated Parameters/Examples -- so calling it
    # unconditionally would replace the bare `"<Component> type."` fallback
    # for every undocumented view. That is not merely churn: `_docsync`
    # refreshes a view's `tp_doc` only while `_is_generic_tp_doc` recognises
    # it, and that predicate knows the bare form. Emitting a full block as the
    # fallback would make every undocumented view's docstring unreclaimable
    # from then on -- a worse bug than the one being fixed, and one that only
    # shows up on a LATER apply.
    # gh-1177: the parent's `create()` @params describe this constructor too
    # (a view takes the same argument list), so they fill in what the view's
    # own Doxygen does not document. One helper, because the `.pyi` beside
    # this reads the same merge -- applying it on one face only is how the
    # first cut of this fix left the two disagreeing again.
    doc_blocks = inherit_ctor_params(
        doc_blocks,
        view["create_fn"],
        C.object_create_name(cfg, obj),
    )
    # gh-1177: a brief is not the only thing worth rendering -- a view whose
    # constructor's PARAMS are documented (its own, or the parent's,
    # inherited just above) showed the full Parameters block in its `.pyi`
    # and `"<Class> type."` at runtime. The question is "is anything
    # authored", and since gh-2401 `_stubs.class_doc_authored` asks it of the
    # builder itself, for every class this file and `_glue` render.
    # gh-2408: and a declared failure or warning, read from the view's
    # overlay -- the one place a view's create_error / warnings resolve for
    # the stub beside this -- so its Raises quotes the message this binding
    # raises.
    _vsynth, _vcfg = S.view_overlay(cfg, obj, view)
    _cls_raises, _cls_warns = S.class_diagnostics(_vcfg, _vsynth)
    _cls_enums = C.enum_choice_docs(cfg, doc_blocks)
    _vinit = C.view_init_params(cfg, obj, view)
    _doc_args = (
        obj,
        ctx["Component"],
        C.state_vars(cfg, obj),
        C.is_no_state(cfg, obj),
        _vinit,
        class_import_line(pkg, ctx["Component"], ctx["module_dir"]),
        ctx.get("py_create_args", ""),
    )
    # gh-1882: the parent's reset(), the view's constructor.
    _reset = Ctx.manifest_reset_is_authors(cfg, obj, init_params=_vinit)
    _doc_kw = dict(
        doc_blocks=doc_blocks,
        manifest_doc=view.get("doc", ""),
        state_docs=C.state_docs(cfg, obj),
        create_fn=view["create_fn"],
        raises=_cls_raises,
        warns=_cls_warns,
        enum_choices=_cls_enums,
        csym=ctx["csym"],
        readback_vars=S.class_state_vars(_vcfg, _vsynth),
        ctor_names=ctx["ctor_names"],
        array_args=C.array_args(cfg, obj),
    )
    ctx["tp_doc_authored"] = S.class_doc_authored(
        *_doc_args, custom_reset=_reset, **_doc_kw
    )
    # gh-2401: the same predicate, asked of the manifest's own prose --
    # what `_docsync` may write over a sacred fragment's tp_doc.
    ctx["tp_doc_declared"] = S.class_doc_authored(
        *_doc_args,
        custom_reset=_reset,
        inputs=S.MANIFEST_CLASS_DOC_INPUTS,
        **_doc_kw,
    )
    ctx["tp_doc"] = _build_ml_doc(
        S.class_runtime_doc(*_doc_args, custom_reset=_reset, **_doc_kw)
        if ctx["tp_doc_authored"]
        else [f"{ctx['Component']} type."]
    )
    ctx.update(
        Ctx.make_module_ctx(
            module,
            pkg,
            C.module_package_resolved(cfg, module),
            C.module_doc(cfg, module),
        )
    )
    ctx["frag_id"] = _view_frag_id(view)
    return ctx


def build_component_ctxs(
    root: Path,
    cfg: dict,
    module: str,
    pkg: str,
    *,
    force_fallback: bool = False,
) -> list[dict]:
    """Build the per-object template contexts for every object in *module*.

    Factored out of :func:`_regenerate_module` so a doc-only refresh can render
    a *reference* fragment (the form jm would generate, carrying the derived
    docstrings) without writing anything or touching the aggregator / CMake.
    Each context is what :func:`_render.render_module_ext_fragment` consumes,
    including the derived ``extra_methods_pymethoddef`` / ``getset_def`` /
    ``tp_doc`` doc slots resolved from the sacred header's Doxygen.

    With *force_fallback* both the header Doxygen **and** the authoritative
    TOML ``doc`` overrides are ignored, so every doc slot renders in its pure
    name-based *scaffold* form. The doc refresh renders both variants and only
    overwrites a fragment slot that still holds the scaffold form (or is
    empty), never a hand-written one.
    """
    if force_fallback:
        # Strip every authoritative `doc` so the render falls all the way back
        # to the name-based default (e.g. "Zero-copy view…", "<Class> type.").
        # A deep copy keeps the real cfg (and its transient _doc_blocks stash)
        # untouched.
        cfg = copy.deepcopy(cfg)
        # gh-2516: and every other module's object a view here is over,
        # whose docs that view's render reads.
        for _obj in C.module_objects(cfg, module) + C.view_parents(
            cfg, module
        ):
            _od = cfg.get(_obj)
            if not isinstance(_od, dict):
                continue
            _od.pop("doc", None)
            for _key in ("methods", "properties"):
                for _entry in _od.get(_key, []) or []:
                    if isinstance(_entry, dict):
                        _entry.pop("doc", None)

    comp_ctxs: list[dict] = []
    view_ctxs: list[dict] = []  # gh-504: appended after all real objects
    for obj in C.module_objects(cfg, module):
        # Parse the sacred header's Doxygen once; stash transiently on cfg so
        # the .pyi generator (_stubs, which receives cfg) sees the same blocks
        # without re-reading. The underscore key is dropped by _config._dump.
        _doc_blocks = (
            {} if force_fallback else _load_doc_blocks(root, obj, cfg)
        )
        cfg.setdefault(obj, {})["_doc_blocks"] = _doc_blocks
        state_vars = C.state_vars(cfg, obj)
        arg_type_ = C.arg_type(cfg, obj)
        return_type_ = C.return_type(cfg, obj)
        perf = C.is_perf(cfg)
        ctx = _make_object_ctx(
            obj,
            module,
            pkg,
            C.project_version(cfg),
            state_vars,
            arg_type_,
            return_type_,
            perf=perf,
            array_args=C.array_args(cfg, obj),
            no_state=C.is_no_state(cfg, obj),
            no_step=C.is_no_step(cfg, obj),
            no_reset=C.is_no_reset(cfg, obj),
            reset_impl=bool(Ctx.declared_reset_impl(cfg, obj)),  # gh-1882
            mutable=C.is_mutable(cfg, obj),
            step_delegates=C.step_delegates(cfg, obj),
            init_params=C.init_params(cfg, obj),
            class_name=C.class_name(cfg, obj),
            opaque_fields=C.opaque_fields(cfg, obj),
            opaque_state=C.is_opaque_state(cfg, obj),
            no_ctor_names=C.no_ctor_names(cfg, obj),
            controllable=C.controllable_state_vars(cfg, obj),
            doc_blocks=_doc_blocks,
            block_sizes=C.project_bench_block_sizes(cfg),
            create_fn=C.object_create_fn(cfg, obj),
            create_why=C.object_create_why(cfg, obj),  # gh-2552
            owner=cfg,
            str_hints=C.state_str_hints(cfg, obj),  # gh-1761
            init_post_parse_impl=C.init_post_parse(cfg, obj),  # gh-1971
        )
        _override_slots = overridden_builtin_slots(
            ctx["component"], C.methods(cfg, obj), ctx
        )
        # gh-1951: which declared methods a built-in keeps, stashed like the
        # doc blocks, so the .pyi emits what the binding does.
        _owned = builtin_owned_members(root, cfg, obj, ctx)
        cfg[obj]["_builtin_owned"] = _owned
        ctx.update(
            Ctx.make_methods_ctx(
                ctx["component"],
                ctx["Component"],
                C.methods(cfg, obj),
                pkg=pkg,
                module_dir=ctx["module_dir"],
                py_create_args=ctx.get("py_create_args", ""),
                no_state=C.is_no_state(cfg, obj),
                serializable=C.is_serializable(cfg, obj),
                doc_blocks=_doc_blocks,
                codecs=C.codecs(cfg),
                builtin_members=_owned,
                enums=C.enums(cfg),  # gh-1021
                records=C.record_scope(cfg, obj),  # gh-1405, gh-2889
                properties=C.properties(cfg, obj),  # gh-1426
                csym=ctx["csym"],
                # gh-1997: the object's own; a view (above) has none.
                extra_methods=C.extra_methods(cfg, obj),
                set_state_status_errors=C.set_state_status_errors(cfg, obj),
            )
        )
        for _slot in unowned_slots(_override_slots, _owned):
            ctx[_slot] = ""
        # gh-1021: see the view path above — one emission for both consumers.
        ctx.update(
            Ctx.make_enum_tables_ctx(
                ctx["component"],
                ctx["Component"],
                C.methods(cfg, obj),
                C.properties(cfg, obj),
                enums=C.enums(cfg),
            )
        )
        ctx.update(
            Ctx.make_properties_ctx(
                ctx["component"],
                ctx["Component"],
                C.properties(cfg, obj),
                frozenset(n for n, _, _ in state_vars),
                doc_blocks=_doc_blocks,
                enums=C.enums(cfg),  # gh-519
                codecs=C.codecs(cfg),  # gh-554
                csym=ctx["csym"],
            )
        )
        # Declared warnings (gh-481) for a module object, filled into its
        # COMPONENT_TYPE_SECTION slots by the aggregator render.
        ctx.update(
            Ctx.make_warnings_ctx(
                ctx["component"], ctx["Component"], C.warnings(cfg, obj)
            )
        )
        # gh-482: a module object's declared create_error, filled into its
        # COMPONENT_TYPE_SECTION slot by the aggregator render.
        ctx.update(
            Ctx.make_errors_ctx(
                ctx["component"],
                C.create_error(cfg, obj),
                C.create_error_message(cfg, obj),
                create_fn=C.object_create_fn(cfg, obj),
                csym=ctx["csym"],
                why=C.object_create_why(cfg, obj),  # gh-2552
            )
        )
        # gh-541/gh-544: a module object's declared destructor contract,
        # filled into its COMPONENT_TYPE_SECTION slots by the aggregator.
        ctx.update(
            fragment_destroy_ctx(cfg, obj, ctx, lends=_borrow.lends(cfg, obj))
        )
        # Stream generator (gh-203): a `--streamable` module object gets the
        # same stream()/__iter__ as a standalone, filled into its
        # COMPONENT_TYPE_SECTION slots; the per-object PyType_Ready for the
        # iterator type rides along in `stream_module_ready` for the aggregator.
        ctx.update(
            Ctx.make_stream_ctx(
                ctx["component"],
                ctx["Component"],
                ctx["ComponentW"],
                streamable=C.is_streamable(cfg, obj),
                async_stream=C.is_async_stream(cfg, obj),
                methods=C.methods(cfg, obj),
                arg_type=arg_type_,
                return_type=return_type_,
                default_block=C.stream_block_default(cfg, obj),
            )
        )
        # Class C __doc__ (tp_doc): the whole class block the .pyi carries
        # (gh-642) -- TOML `doc` > the constructor's @brief for its summary;
        # gh-602: the constructor is `create_fn` when one is declared -- and
        # the generic one-liner when nothing in it is authored.
        # gh-805 §F: same derivation the .pyi beside it uses.
        _cls_raises, _cls_warns = S.class_diagnostics(cfg, obj)
        # gh-901: per-choice enum docs, from the same header read.
        _cls_enums = C.enum_choice_docs(cfg, _doc_blocks)
        _doc_args = (
            obj,
            ctx["Component"],
            state_vars,
            C.is_no_state(cfg, obj),
            C.init_params(cfg, obj),
            class_import_line(pkg, ctx["Component"], ctx["module_dir"]),
            ctx.get("py_create_args", ""),
        )
        _reset = Ctx.manifest_reset_is_authors(cfg, obj)
        _doc_kw = dict(
            doc_blocks=_doc_blocks,
            manifest_doc=cfg.get(obj, {}).get("doc", ""),
            state_docs=C.state_docs(cfg, obj),
            create_fn=C.object_create_fn(cfg, obj),
            raises=_cls_raises,
            warns=_cls_warns,
            enum_choices=_cls_enums,
            csym=ctx["csym"],
            readback_vars=S.class_state_vars(cfg, obj),
            ctor_names=ctx["ctor_names"],
            array_args=C.array_args(cfg, obj),
        )
        # gh-2401: the one predicate (`_stubs.class_doc_authored`), which
        # `_docsync` reads back from this slot rather than asking again.
        ctx["tp_doc_authored"] = S.class_doc_authored(
            *_doc_args, custom_reset=_reset, **_doc_kw
        )
        # gh-2401: the same predicate, asked of the manifest's own prose --
        # what `_docsync` may write over a sacred fragment's tp_doc.
        ctx["tp_doc_declared"] = S.class_doc_authored(
            *_doc_args,
            custom_reset=_reset,
            inputs=S.MANIFEST_CLASS_DOC_INPUTS,
            **_doc_kw,
        )
        ctx["tp_doc"] = _build_ml_doc(
            S.class_runtime_doc(*_doc_args, custom_reset=_reset, **_doc_kw)
            if ctx["tp_doc_authored"]
            else [f"{ctx['Component']} type."]
        )
        # Nested-module slots: override `module` to the cname (the fragment
        # file is <cname>_ext_<comp>.c) and supply `module_tp` for the dotted
        # tp_name. For a flat module these equal today's values (zero churn).
        ctx.update(
            Ctx.make_module_ctx(
                module,
                pkg,
                C.module_package_resolved(cfg, module),
                C.module_doc(cfg, module),
            )
        )
        # gh-504: a real object's fragment id is its component name (today's
        # behaviour); a view (below) overrides it so its fragment file differs.
        ctx["frag_id"] = ctx["component"]
        # gh-1448: who owns this fragment's content, set HERE -- the one
        # place every render path (apply's replay, `_docsync`, `adopt`)
        # builds its ctx from -- so no path can render the wrong banner.
        ctx["fragment_kind"] = C.fragment_kind(cfg, obj)
        comp_ctxs.append(ctx)
        # gh-504: each view of this object becomes an extra ctx — a second
        # PyTypeObject over the same core. Collected and appended AFTER every
        # real object so the zip(object_names, comp_ctxs) pairing downstream
        # (which walks module_objects, excluding views) stays aligned.
        # gh-2516: only the views this module registers; one that names
        # another module is rendered there, below.
        for view in C.views(cfg, obj):
            if C.view_module(cfg, obj, view) != module:
                continue
            _vctx = _make_view_ctx(
                root, cfg, module, pkg, obj, view, _doc_blocks
            )
            # A view has no manifest table: its PARENT's key governs it.
            _vctx["fragment_kind"] = C.fragment_kind(cfg, obj)
            view_ctxs.append(_vctx)
    # gh-2516: views over another module's object that register their class
    # here. Rendered exactly as a home view is, from the parent's header
    # docs, with this module's slots (`module_tp`, the fragment's name).
    _parents = C.view_parents(cfg, module)
    for parent, view in C.module_views(cfg, module):
        if parent not in _parents:
            continue
        _pblocks = (
            {} if force_fallback else _load_doc_blocks(root, parent, cfg)
        )
        cfg.setdefault(parent, {})["_doc_blocks"] = _pblocks
        _vctx = _make_view_ctx(root, cfg, module, pkg, parent, view, _pblocks)
        _vctx["fragment_kind"] = C.fragment_kind(cfg, parent)
        view_ctxs.append(_vctx)
    comp_ctxs.extend(view_ctxs)
    return comp_ctxs


_DEFERRED_REGEN: "dict[tuple[str, str], tuple] | None" = None


@contextmanager
def deferred_module_regen() -> "Iterator[None]":
    """Coalesce ``_regenerate_module`` calls to one per module (gh-698).

    Every mutating command finishes by regenerating its whole module —
    aggregator, CMakeLists, every per-object fragment, the module ``.pyi``.
    That is right for a single command, and quadratic for ``apply``, which
    replays one command **per method**: a module with M objects and N methods
    regenerates all M objects N times, and only the last pass survives.

    Measured on a synthetic 6-object / 48-method project, this was 1.4 s of a
    1.6 s replay — the dominant cost once the manifest rewrites (see
    ``_config.scratch_writes``) were removed, and between them the reason
    doppler's apply never finished rather than merely being slow.

    Deferring is sound because the calls are idempotent and the arguments
    accumulate: each records the *live* ``cfg`` dict, which the replay keeps
    mutating, so the single flush at exit renders the final state — exactly
    what the last call would have produced. Intermediate renders were only
    ever overwritten.

    Only ``apply``'s replay uses this. An ordinary ``jm method`` still
    regenerates immediately, because its caller expects the files on disk when
    the command returns.
    """
    global _DEFERRED_REGEN
    prev = _DEFERRED_REGEN
    _DEFERRED_REGEN = {}
    try:
        yield
    except BaseException:
        # gh-1037: the flush renders the FINAL state, and an aborted body has
        # none. Flushing anyway rendered a manifest caught mid-replay --
        # `_apply._replay` creates every object before replaying any method,
        # so an object with `[X.destroy] exit = "m"` has no methods yet -- and
        # the render raised `ValueError: exit 'm' is not a declared method.
        # Declared: none.` from inside a `finally`, which REPLACES the
        # exception being propagated. So the user's real error was discarded
        # and reported as a false statement about an unrelated object, in a
        # module the change never touched. Everything this writes goes to the
        # throwaway temp tree that the abort is about to discard, so there is
        # nothing to salvage by trying.
        _DEFERRED_REGEN = prev
        raise
    pending, _DEFERRED_REGEN = _DEFERRED_REGEN, prev
    for root, module, pkg, drop, released in (pending or {}).values():
        # Re-read rather than replay a stored cfg. Each command does its
        # own `C.load(root)`, so a captured cfg is a *snapshot* of the
        # manifest partway through the replay — and rendering the last
        # snapshot is not the same as rendering the final state. A method
        # whose `[codec.X]` is declared by a later step is present in that
        # snapshot while its codec is not, which the immediate path never
        # saw because it rendered before the method existed at all.
        _regenerate_module_now(root, C.load(root), module, pkg, drop, released)


def _regenerate_module(
    root: Path,
    cfg: dict,
    module: str,
    pkg: str,
    drop_members: "frozenset[str]" = frozenset(),
    released_conditions: "frozenset[str]" = frozenset(),
    *,
    report: bool = True,
) -> None:
    """Regenerate a module's generated files, or defer under a replay.

    *drop_members* names the bindings this command's edit stopped
    rendering, exactly (`dropped_members`, gh-2922). gh-770 carries a binding the fresh render lacks, on the
    assumption it is hand-written — and a member `jm remove` deleted looks
    exactly like one. Naming it here is what separates the two.

    *released_conditions* are the warning conditions `jm remove warning` has
    just dropped (gh-2827): the constructor's warning block under one is jm's
    to drop, where under any other condition it may be the author's.

    *report* False keeps what a kept fragment still lacks unsaid
    (`_docsync.warn_fragment_drift`): for a caller that applies the
    manifest next (`_regenerate.run`), whose apply asks the same of the
    same file and says it once, with the trailer that counts it (gh-3011).
    A deferred regenerate reports when it is flushed.
    """
    if _DEFERRED_REGEN is not None:
        # Keyed by (root, module) so repeated calls collapse; the value is
        # replaced each time so the flush uses the newest pkg for that module,
        # but the drop sets accumulate — a replay may remove several members
        # before the single flush, and losing any of them resurrects it.
        _prev = _DEFERRED_REGEN.get((str(root), module))
        _drop = (_prev[3] | drop_members) if _prev else drop_members
        _rel = (
            (_prev[4] | released_conditions) if _prev else released_conditions
        )
        _DEFERRED_REGEN[(str(root), module)] = (
            root,
            module,
            pkg,
            _drop,
            _rel,
        )
    else:
        _regenerate_module_now(
            root,
            cfg,
            module,
            pkg,
            drop_members,
            released_conditions,
            report=report,
        )
    # gh-2516: a view in another module shares this module's object's
    # surface, so its module's binding, stub and link line change with it.
    # Empty unless a view names a module, so nothing else is re-rendered.
    # One level, not a closure: a host's own objects did not change.
    #
    # gh-2922: with the names this command dropped -- a view there binds the
    # parent's members, and its fragment is kept like any other, so a row a
    # removal took out would otherwise stay as if the author wrote it. They
    # are exact names, so a host's own bindings are not touched.
    for host in C.view_host_modules(cfg, module):
        if _DEFERRED_REGEN is not None:
            _prev = _DEFERRED_REGEN.get((str(root), host))
            _DEFERRED_REGEN[(str(root), host)] = (
                root,
                host,
                pkg,
                (_prev[3] if _prev else frozenset()) | drop_members,
                _prev[4] if _prev else frozenset(),
            )
        else:
            _regenerate_module_now(
                root, cfg, host, pkg, drop_members, report=report
            )


def _write_module_test_and_bench(
    root: Path, cname: str, fns: list[dict]
) -> None:
    """Scaffold a module's C test and benchmark, create-only (gh-1034).

    An object has had both since the beginning; a module whose surface is free
    functions had neither, nor a target for either, so a consumer that wanted
    them hand-wrote and hand-registered them. doppler ended up with five such
    registrations — and two of the component-name defects it later reported
    (a benchmark writing a JSON filename nothing opens) exist precisely
    because nothing generated the target, so nothing generated the string.
    A generated target cannot get its own component name wrong.

    **Create-only.** These are the author's files the moment they exist; a
    regeneration that stamped over a written benchmark would delete the one
    thing jm cannot produce. Same contract as the object pair.
    """
    smoke, checks = R.module_fn_smoke_calls(fns, owner=root)
    ctx = {
        # gh-1583: the tests include the project's headers, in its layout.
        **INC.ctx_slots(root),
        # gh-2427: and the module core's header, where the layout puts it.
        **INC.native_slots(root, cname),
        "module": cname,
        "scaffold_checks": str(checks),
        "module_fn_smoke_calls": smoke,
        "bench_todo": Ctx.bench_todo_for_functions(
            cname,
            [CSYM.stem(root, f["name"]) for f in fns],
            csym=CSYM.stem(root, cname),
        ),
    }
    for kind, tmpl, shared_tmpl in (
        ("test", R.MODULE_TEST_C, R.JM_TEST_H),
        ("bench", R.MODULE_BENCH_C, R.JM_BENCH_H),
    ):
        # The shared harness, written once per project. A quoted include
        # resolves against the including file's own directory, which is how
        # an object's test finds it — so a module's test in the same
        # directory needs it present for the identical reason, and a
        # function-only project had never had anything write it. It stays
        # at the tree's root in the mirrored layout (gh-2423), where the
        # target's include path finds it instead.
        harness = root / INC.harness_rel(INC.NATIVE_FILES[kind][0])
        if not harness.exists():
            harness.parent.mkdir(parents=True, exist_ok=True)
            # Rendered: jm_test.h spells its includes by the layout.
            _write(harness, R.render(shared_tmpl, ctx))
        dest = INC.native_path(root, kind, cname)
        if dest.exists():
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        _write(dest, R.render(tmpl, ctx))


def _module_extra_files(
    root: Path,
    cname: str,
    comp_ctxs: "list[dict]",
    owner: "INC.Owner | None" = None,
) -> "set[str]":
    """The hand-written ``*_extra.c`` / ``*_prologue.c`` hooks module *cname*
    has on disk.

    jm never creates or modifies these — they exist so a hand-written type
    survives regeneration — but the aggregator has to ``#include`` them, so
    which ones exist is an input to its render.

    gh-862: the prologue hook goes BEFORE the fragments. Every other
    hand-written file here is included after the code that would use it, so C
    shared by two objects' bindings had nowhere to live that both could call —
    doppler duplicated ~55 lines of ``read_dict()`` verbatim across two sacred
    fragments rather than pick one to include from the other.
    """
    # *owner*: the manifest in hand -- under a replay *root*'s is the
    # replay's, which may not place the module's directory yet (gh-2459).
    ext_dir = INC.src_path(root, cname, owner)
    found: set[str] = set()
    for ctx in comp_ctxs:
        comp = ctx.get("frag_id", ctx["component"])
        if (ext_dir / f"{cname}_ext_{comp}_extra.c").exists():
            found.add(f"{cname}_ext_{comp}_extra.c")
    for name in (f"{cname}_ext_extra.c", f"{cname}_ext_prologue.c"):
        if (ext_dir / name).exists():
            found.add(name)
    return found


def module_enum_c(comp_ctxs: "list[dict]") -> str:
    """The C jm renders that a kept file of a module can name (gh-2948).

    Each object's fragment as *comp_ctxs* renders it: what the module's
    fragments and hooks have to agree with (`_enumc.migrate`,
    `_enumc.hook_errors`). The module functions' enum names are not here:
    the aggregator defines them after every ``#include``, so no kept file
    can use one.

    >>> module_enum_c([])
    ''
    """
    return "\n".join(R.render_module_ext_fragment(c) for c in comp_ctxs)


def _fragment_enum_ctxs(
    root: Path,
    cname: str,
    comp_ctxs: list[dict],
    writable: "Callable[[Path, Path], bool] | None" = None,
) -> list[dict]:
    """*comp_ctxs* with each object's enums cut to what its fragment defines.

    gh-2344: a module object publishes only the enums its sacred fragment
    defines a table for (:func:`_enumc.fragment_publication`). The aggregator
    and the package ``__init__.py`` re-export (gh-2372) both read the module's
    enums through this; the module stub asks the same question of the same
    file, so all three name one list.
    """
    return [
        {
            **ctx,
            "enum_publish_entries": _enumc.fragment_publication(
                root,
                cname,
                ctx.get("frag_id", ctx["component"]),
                ctx.get("enum_publish_entries") or [],
                writable,
            ),
        }
        for ctx in comp_ctxs
    ]


def render_module_ext_c(
    root: Path,
    cfg: dict,
    module: str,
    pkg: str,
    comp_ctxs: "list[dict] | None" = None,
    functions: "list[dict] | None" = None,
    extra_files: "set[str] | None" = None,
) -> str:
    """The module aggregator ``<cname>_ext.c``, rendered from *cfg*.

    Extracted from :func:`_regenerate_module_now` (gh-1181) so the writer and
    the drift oracle call ONE thing. The oracle's whole job is to render a
    generated file from the real manifest and compare it against what `apply`
    left on disk, and a second copy of this argument list would drift into
    disagreeing with the first — at which point the gate reports jm's own
    divergence rather than the manifest's, which is worse than no gate.

    *comp_ctxs*, *functions* and *extra_files* are the caller's already-built
    values; omitted, they are derived here. The regenerate path passes its
    own because it has just built them, and because ``extra_files`` is a fact
    about the DIRECTORY (which hand-written ``*_extra.c`` hooks exist) rather
    than about the manifest — deriving it identically on both sides is what
    keeps the comparison about the manifest.
    """
    mp = C.module_paths(module)
    if comp_ctxs is None:
        comp_ctxs = build_component_ctxs(root, cfg, module, pkg)
    if functions is None:
        functions = C.resolved_functions(cfg, module)  # gh-2889
    if extra_files is None:
        extra_files = _module_extra_files(root, mp.cname, comp_ctxs, cfg)
    comp_ctxs = _fragment_enum_ctxs(
        root,
        mp.cname,
        comp_ctxs,
        # gh-2948: a fragment jm may not write keeps its older enum names.
        lambda real, frag: C.may_write_module_file(
            _REPLAYED_CFG or cfg, module, real, frag
        ),
    )
    module_ctx = Ctx.make_module_ctx(
        module,
        pkg,
        C.module_package_resolved(cfg, module),
        C.module_doc(cfg, module),
    )
    return R.render_module_ext_aggregator(
        module,
        comp_ctxs,
        functions,
        extra_files,
        extra_types=C.extra_types(cfg, module),
        # gh-353: a module function's enum param needs the SSOT enum tables.
        enums=C.enums(cfg),
        # gh-645: `[module.X] doc` -> m_doc, the same string the re-export
        # __init__.py docstring gets.
        module_doc_c=module_ctx["module_doc_c"],
        # gh-2755: a function's record type is qualified by the package
        # the module's classes are imported from (gh-1486).
        module_tp=module_ctx["module_tp"],
        # gh-643: the module header's Doxygen for its free functions — the
        # same blocks the .pyi derives from (gh-384), so `help(fn)` and the
        # stub carry the same text.
        fn_doc_blocks=_load_module_doc_blocks(root, module),
        procglobal=_procglobal.rendezvous_c(cfg, module),
        layout=INC.ctx_slots(cfg),
        owner=cfg,
    )


def jm_owned_functions(
    cfg: dict,
    ctx: dict,
    rendered: str,
    *,
    kept: "dict[str, str]",
    into: str,
) -> "tuple[str, ...]":
    """Fragment functions jm regenerates rather than keeps as the author's.

    A module fragment is sacred, so a re-render keeps each function body it
    finds by name (gh-770). That is right for a wrapper the author may have
    written, and wrong for one with no authoring path, whose every byte is
    the manifest. Kept, those go on saying what the manifest USED to say.

    - gh-541: the teardown wrappers of an object that declares
      ``[<obj>.destroy]``. Whether ``__exit__`` propagates a failed close
      is the declaration, and a body from before it swallows the status.
    - gh-2187: a teardown wrapper whose body is jm's own render for the
      OTHER lending status (`_relent_teardown`). A lending object's
      ``destroy()`` and ``__exit__`` park the state for ``tp_dealloc``;
      every other object's free it. Kept, an object that started lending
      after its fragment was written went on freeing under the views it
      lends, and one that stopped kept a body parking into a field its
      struct no longer has, which does not compile. Any other body is the
      author's: kept, and named by `_docsync`'s ``deferred-free`` marker.
    - gh-2055: every record dtype builder (`_record.dtype_builders`). It is
      the declared columns, so a kept one describes the old element while
      the element contract asserts the new one.
    - gh-2918: the stream generator's glue (`_is_stream_glue`), which
      calls the producer method the manifest resolves.

    A teardown that parks is taken from the render only where the text it
    lands in declares `PARK_FIELD`. *into* is the fresh render for a verb,
    so that always holds; for `jm apply` it is the fragment on disk, whose
    struct apply first reconciles (`reconcile_struct_fields`, gh-2227), so
    it holds there too unless the struct could not be read. There the body
    stays as it is and the marker names it.

    One answer for both writers of a fragment: `_regenerate_module_now`
    regenerates these instead of restoring them, and `jm apply`
    (`_docsync.refresh_module_fragment_docs`) overwrites them from its
    reference render. Two lists here would be the gh-541 pair again, with
    one of them missing the next addition.

    Parameters
    ----------
    cfg : dict
        The project manifest.
    ctx : dict
        The fragment's component context (`build_component_ctxs`).
    rendered : str
        A FRESH render of the fragment, so the names come from jm's own
        emission rather than from a file a formatter may have reshaped.
    kept : dict of str to str
        The function bodies the restore would keep, by name
        (`_extract_c_function_bodies` of the fragment on disk).
    into : str
        The text the bodies are restored into: the fresh render for a verb
        (`_regenerate_module_now`), the fragment on disk for `jm apply`.

    Returns
    -------
    tuple of str
        The function names, in the order above.
    """
    _w = ctx["ComponentW"]
    names = (f"{_w}_destroy", f"{_w}_exit")
    teardown = (
        names
        if C.destroy_spec(cfg, ctx["component"])
        else _relent_teardown(cfg, ctx, rendered, kept, names)
    )
    if _declares_park(rendered) and not _declares_park(into):
        teardown = ()
    # gh-2272: the same for a teardown that waits on the in-flight count.
    if _declares_inflight(rendered) and not _declares_inflight(into):
        teardown = ()
    # gh-2889: the wrapper of a `single` method whose columns are a declared
    # struct's (`_record.resolved`). Like a dtype builder, its record build
    # is the declaration: restored, it filled the old columns into a
    # descriptor naming the new ones, and the new field read `<NULL>`. Every
    # method the component and its views declare, under this fragment's
    # wrapper prefix; a name the fragment does not hold matches nothing.
    comp = ctx["component"]
    scope = C.record_scope(cfg, comp)
    rows = C.methods(cfg, comp) + [
        m for v in C.views(cfg, comp) for m in C.view_methods(v)
    ]
    shared = tuple(
        f"{_w}_{m['name']}"
        for m in rows
        if truthy(m.get("single"))
        and not m.get("result_fields")
        and _record.declared_struct(m, scope)
    )
    # gh-2918: the stream generator's glue, which tracks the producer
    # method and has nothing in it to author (`_is_stream_glue`). The
    # re-render a verb used to do refreshed it only because it re-rendered
    # everything; a kept fragment's, updated in place, kept calling the old
    # producer.
    _rendered = _extract_c_function_bodies(rendered)
    _streams = any("StreamIter" in n for n in _rendered)
    stream = tuple(n for n in _rendered if _is_stream_glue(n, _streams))
    return teardown + _record.dtype_builders(rendered) + shared + stream


#: One struct member declaration, its name captured. Read on comment-masked
#: code, one declaration per line.
_FIELD_DECL_RE = re.compile(r"[\w\s*]*?[\s*](\w+)\s*;")

#: jm's own prefix: the borrow record, the parked state, the in-flight
#: count, a retained owner. An author's member never starts with it.
_JM_PREFIX = "_jm_"


def _jm_field(name: str, owners: "frozenset[str]") -> bool:
    """Whether struct member *name* is jm's (gh-2227).

    A ``_jm_*`` name always is. A constructor capsule's ``_<param>_owner``
    (gh-790) is jm's only when the render declares it -- *owners*, read from
    the manifest's render -- because the shape alone also fits a member the
    author named that way.

    >>> _jm_field("_jm_inflight", frozenset())
    True
    >>> _jm_field("_cache_owner", frozenset())
    False
    >>> _jm_field("_clk_owner", frozenset({"_clk_owner"}))
    True
    """
    return name.startswith(_JM_PREFIX) or name in owners


def _render_owners(reference: str) -> "frozenset[str]":
    """The ``_<param>_owner`` members a fresh render releases in dealloc."""
    return frozenset(
        re.findall(r"Py_XDECREF\(self->(_\w+_owner)\);", reference)
    )


def reconcile_struct_fields(text: str, reference: str, Component: str):
    r"""*text* with its object struct's jm fields made *reference*'s (gh-2227).

    A module fragment is sacred, and `apply` restores its members into it
    rather than re-rendering it. Its ``typedef struct {...} <C>Object;``
    was never revisited, so a binding apply added that writes a field jm
    declares -- a borrow's ``_jm_borrowed``, a retained owner -- did not
    compile, and a lending object could not be given ``_jm_parked``.

    The fields are jm's (`_jm_field`): those the fresh render declares and
    *text* lacks are added after ``handle``, where the template puts them;
    those *text* declares and the render does not are removed. Every other
    line is the author's and is left where it is. What is jm's is decided
    by the ``_jm_`` prefix and, for a constructor capsule's owner, by the
    render -- so an author's ``_cache_owner`` is never touched, and an owner
    whose param the manifest dropped stays too, never set again and so
    NULL, its dealloc release harmless.

    Returns ``(text, added, removed)``, the field names that moved; *text*
    unchanged when none did.

    Examples
    --------
    >>> disk = ("typedef struct {\n    PyObject_HEAD\n"
    ...         "    p_state_t *handle;\n    int mine;\n} PObject;\n")
    >>> ref = ("typedef struct {\n    PyObject_HEAD\n"
    ...        "    p_state_t *handle;\n"
    ...        "    PyObject *_jm_retain_attach_t;  /* keeps t */\n"
    ...        "} PObject;\n")
    >>> out, added, removed = reconcile_struct_fields(disk, ref, "P")
    >>> print(out, end="")
    typedef struct {
        PyObject_HEAD
        p_state_t *handle;
        PyObject *_jm_retain_attach_t;  /* keeps t */
        int mine;
    } PObject;
    >>> added, removed
    (['_jm_retain_attach_t'], [])
    >>> reconcile_struct_fields(out, disk, "P")[1:]
    ([], ['_jm_retain_attach_t'])
    """
    from ._docsync import _code_mask

    pat = re.compile(
        rf"typedef\s+struct\s*\{{\n(.*?)\}}\s*{Component}Object\s*;",
        re.S,
    )

    owners = _render_owners(reference)

    def fields(body: str) -> "list[tuple[str, str]]":
        out = []
        for line in body.splitlines(True):
            m = _FIELD_DECL_RE.match(_code_mask(line))
            if m and _jm_field(m.group(1), owners):
                out.append((m.group(1), line))
        return out

    on_disk = list(pat.finditer(text))
    rendered = list(pat.finditer(reference))
    if len(on_disk) != 1 or len(rendered) != 1:
        return text, [], []
    body = on_disk[0].group(1)
    have = fields(body)
    want = fields(rendered[0].group(1))
    if [n for n, _ in have] == [n for n, _ in want]:
        return text, [], []
    jm_lines = {line for _, line in have}
    keep = [ln for ln in body.splitlines(True) if ln not in jm_lines]
    at = next(
        (
            i + 1
            for i, ln in enumerate(keep)
            if re.search(r"\*\s*handle\s*;", ln)
        ),
        next((i + 1 for i, ln in enumerate(keep) if "PyObject_HEAD" in ln), 0),
    )
    new_body = "".join(keep[:at] + [ln for _, ln in want] + keep[at:])
    s, e = on_disk[0].span(1)
    have_n = {n for n, _ in have}
    want_n = {n for n, _ in want}
    return (
        text[:s] + new_body + text[e:],
        [n for n, _ in want if n not in have_n],
        [n for n, _ in have if n not in want_n],
    )


#: A statement reading a struct member through ``self``, the name captured.
_FIELD_USE_RE = re.compile(r"self\s*->\s*(\w+)\b")


#: A C comment, block or line (gh-2918's dealloc comparison).
_C_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)


def reconcile_dealloc(text: str, reference: str, ComponentW: str):
    r"""*text*'s ``tp_dealloc`` releasing exactly *reference*'s jm fields.

    The partner of :func:`reconcile_struct_fields` (gh-2227): a field the
    struct gains is released here, and one it loses is no longer touched.
    Only the lines that read a jm field are jm's -- the parked state's free,
    the in-flight count's, a kept owner's ``Py_XDECREF``. Every other line
    stays as it is, which matters: a fragment from an older jm frees buffers
    of its own here that its kept wrappers still allocate. jm's lines go
    before ``tp_free``, after the destroy call, in the render's order.

    Returns ``(text, changed)``.

    Examples
    --------
    >>> disk = ("static void\nP_dealloc(PObject *self)\n{\n"
    ...         "    if (self->handle)\n        p_destroy(self->handle);\n"
    ...         "    free(self->_old_buf);\n"
    ...         "    Py_TYPE(self)->tp_free((PyObject *)self);\n}\n")
    >>> ref = ("static void\nP_dealloc(PObject *self)\n{\n"
    ...        "    if (self->handle)\n        p_destroy(self->handle);\n"
    ...        "    Py_XDECREF(self->_jm_retain_attach_t);\n"
    ...        "    Py_TYPE(self)->tp_free((PyObject *)self);\n}\n")
    >>> out, changed = reconcile_dealloc(disk, ref, "P")
    >>> print(out, end="")
    static void
    P_dealloc(PObject *self)
    {
        if (self->handle)
            p_destroy(self->handle);
        free(self->_old_buf);
        Py_XDECREF(self->_jm_retain_attach_t);
        Py_TYPE(self)->tp_free((PyObject *)self);
    }
    >>> reconcile_dealloc(out, ref, "P")[1]
    False
    """
    name = f"{ComponentW}_dealloc"
    on_disk = _extract_c_function_bodies(text).get(name)
    rendered = _extract_c_function_bodies(reference).get(name)
    if not on_disk or not rendered:
        return text, False
    from ._docsync import _code_mask

    owners = _render_owners(reference)

    def jm(line: str) -> bool:
        return any(
            _jm_field(n, owners)
            for n in _FIELD_USE_RE.findall(_code_mask(line))
        )

    # The handle's teardown is jm's too, in whichever form jm renders it --
    # its guard and destroy call change with `[<obj>.destroy]` (gh-541) --
    # so each form is asked of the one emitter, for the destroy function
    # the render calls, and taken out WHOLE: an author's line inside the
    # guard, or touching the handle anywhere else, is not jm's and stays
    # in what is compared.
    from ._context._destroy import handle_teardown

    def flat(text: str) -> str:
        return re.sub(r"\s+", "", _C_COMMENT_RE.sub("", text))

    _dfn = re.search(r"(\w+)\(self->handle\)", _C_COMMENT_RE.sub("", rendered))
    teardowns = (
        [
            flat(handle_teardown(_dfn.group(1), fallible=f))
            for f in (True, False)
        ]
        if _dfn
        else []
    )

    def bare(body: str) -> str:
        # The dealloc with jm's lines, its teardown and every comment taken
        # out, and no whitespace: what is left is what the author wrote.
        code = flat("".join(ln for ln in body.splitlines(True) if not jm(ln)))
        for t in teardowns:
            if t in code:
                return code.replace(t, "", 1)
        return code

    # gh-2918: one that is jm's render but for its jm lines -- the author
    # wrote nothing in it -- is re-rendered whole, as a verb always did,
    # so the render's own order and comments come with them (gh-2187's
    # parking note). One the author edited keeps every line of theirs.
    if bare(on_disk) == bare(rendered):
        if on_disk == rendered:
            return text, False
        return text.replace(on_disk, rendered, 1), True
    lines = on_disk.splitlines(True)
    want = [ln for ln in rendered.splitlines(True) if jm(ln)]
    if [ln.strip() for ln in lines if jm(ln)] == [ln.strip() for ln in want]:
        return text, False
    keep = [ln for ln in lines if not jm(ln)]
    at = next(
        (i for i, ln in enumerate(keep) if "tp_free" in ln), len(keep) - 1
    )
    new = "".join(keep[:at] + want + keep[at:])
    return text.replace(on_disk, new, 1), True


def _declares_park(text: str) -> bool:
    """Whether *text*'s object struct declares `PARK_FIELD` (gh-2187).

    Read as code, comments and strings masked, in any layout: the
    declaration is ``<stem>_state_t *_jm_parked;``, and every use of the
    field is ``self->_jm_parked``, which never follows a ``*``.

    Examples
    --------
    >>> _declares_park("typedef struct {\\n    p_o_state_t * _jm_parked ;")
    True
    >>> _declares_park("if (self->_jm_parked) f(self->_jm_parked);")
    False
    >>> _declares_park("/* p_o_state_t *_jm_parked; */")
    False
    """
    from ._docsync import _code_mask

    return re.search(rf"\*\s*{PARK_FIELD}\s*;", _code_mask(text)) is not None


def _declares_inflight(text: str) -> bool:
    """Whether *text*'s object struct declares the in-flight count (gh-2272).

    Examples
    --------
    >>> _declares_inflight("    jm_inflight_t _jm_inflight;  /* x */")
    True
    >>> _declares_inflight("jm_inflight_wait(&self->_jm_inflight)")
    False
    """
    from ._docsync import _code_mask

    return (
        re.search(
            rf"\bjm_inflight_t\s+{_inflight.FIELD}\s*;", _code_mask(text)
        )
        is not None
    )


def _relent_teardown(
    cfg: dict,
    ctx: dict,
    rendered: str,
    kept: "dict[str, str]",
    names: "tuple[str, ...]",
) -> "tuple[str, ...]":
    """The teardown wrappers in *kept* that jm wrote for ANOTHER lending
    (gh-2187) or GIL-release (gh-2272) status, and so are jm's to re-render.

    A teardown waits for a released call only on an object that releases
    one, so a module object that gained a ``nogil`` method after its
    fragment was written kept a ``destroy()`` that freed under it -- the
    ordinary sequence, ``jm object --module`` then ``jm method --nogil``.

    Compared token for token (`_docsync._norm_unit`): a formatter's layout,
    a comment or a docstring is not an edit, and a body the author changed
    in any other way is not this. The other render is
    `fragment_destroy_ctx` with ``lends`` flipped over the same context --
    the one call the fragment itself was rendered through -- and it is
    rendered only for a wrapper that differs from *rendered* at all, which
    on an up-to-date fragment is none.
    """
    from ._docsync import _norm_unit

    now = _extract_c_function_bodies(rendered)
    stale = [
        n
        for n in names
        if n in kept and n in now and _norm_unit(kept[n]) != _norm_unit(now[n])
    ]
    if not stale:
        return ()
    obj = ctx["component"]
    lends = _borrow.lends(cfg, obj)
    releases = any(truthy(m.get("nogil")) for m in C.methods(cfg, obj))
    others = [
        _extract_c_function_bodies(
            R.render_module_ext_fragment(
                {
                    **ctx,
                    **fragment_destroy_ctx(
                        cfg, obj, ctx, lends=lnd, releases=rel
                    ),
                }
            )
        )
        for lnd in (lends, not lends)
        for rel in (releases, not releases)
        if (lnd, rel) != (lends, releases)
    ]
    return tuple(
        n
        for n in stale
        if any(
            n in other and _norm_unit(kept[n]) == _norm_unit(other[n])
            for other in others
        )
    )


def kept(path: Path) -> None:
    """Say that a member verb left *path* alone (gh-2843).

    Called where :func:`_config.may_write_module_file` answered no for a file
    that exists: one the project names in ``[project] status_allow``, which
    `jm apply` never rewrites either. The line stands beside the verb's
    ``update`` lines, so a change the author now has to make by hand -- a new
    object's registration in a kept aggregator, say -- is not a silence.
    """
    print(f"  keep    {path}  ([project] status_allow)")


def bound_members(
    root: Path, cfg: dict, module: str, pkg: str
) -> "dict[str, frozenset[str]]":
    """The member names each of *module*'s fragments binds under *cfg*, by
    fragment id: the ``PyMethodDef`` / ``PyGetSetDef`` rows of its fresh
    render.

    A verb that takes members out of the manifest without naming each --
    `jm remove state` drops the field's accessors -- asks this before and
    after its edit, and what a fragment bound and no longer does is what
    it dropped (`dropped_members`, gh-2918). By fragment, because two
    objects may each bind ``get_gain``.
    """
    from . import _docsync as D

    out: "dict[str, frozenset[str]]" = {}
    for ctx in build_component_ctxs(root, cfg, module, pkg):
        text = R.render_module_ext_fragment(ctx)
        mask = D._code_mask(text)
        out[ctx.get("frag_id", ctx["component"])] = frozenset(
            n
            for array_re in (D._METHODS_RE, D._GETSET_RE)
            for n in D._array_names(text, mask, array_re)
        )
    return out


def dropped_members(
    before: "dict[str, frozenset[str]]", after: "dict[str, frozenset[str]]"
) -> "frozenset[str]":
    """The names some fragment bound *before* and binds no longer *after*.

    >>> dropped_members({"a": frozenset({"get_g", "x"}),
    ...                  "b": frozenset({"get_g"})},
    ...                 {"a": frozenset({"x"}), "b": frozenset({"get_g"})})
    frozenset({'get_g'})
    """
    return frozenset(
        n
        for fid, names in before.items()
        for n in names - after.get(fid, frozenset())
    )


def _reglued_members(cfg: dict, ctx: dict) -> "list[str]":
    """The members of *ctx*'s class whose binding a member verb takes from
    the fresh render, wrapper and table row, whatever the fragment holds.

    - gh-1951: a built-in a verb's method replaced, or one a removed
      method gives back. Kept, the wrapper goes on calling the other's
      function under its flags. ``_reglue`` names it and, when only one
      view's class changes, that view.
    - gh-1012: a view's signature override, which reuses a name the
      fragment already binds for the old signature.

    One list for both writers of a verb's fragment, the in-place update and
    the re-render.
    """
    comp = ctx["component"]
    out = []
    name, only = cfg.get(comp, {}).get("_reglue", ("", ""))
    # Every class of the object inherits the member, so each takes its own
    # render's; a view's removal changes that view's class alone.
    if name and (not only or ctx.get("frag_id") == only.lower()):
        out.append(name)
    # A view is found by frag_id (the lowercased class_name), the only
    # thing tying a fragment back to its view.
    if ctx.get("frag_id") and ctx["frag_id"] != comp:
        for v in C.views(cfg, comp):
            if v.get("class_name", "").lower() == ctx["frag_id"]:
                out += C.view_signature_override_members(cfg, comp, v)
    return out


def _fragment_in_place(
    cfg: dict,
    ctx: dict,
    rel: str,
    existing: str,
    reference: str,
    fb: str,
    drop_members: "frozenset[str]",
    released_conditions: "frozenset[str]",
    held: bool = False,
) -> str:
    """A member verb's update of a kept fragment, made in place (gh-2918).

    `_docsync.reconcile_fragment` -- the reconcile `jm apply` runs -- does
    the work, over the fragment on disk. A verb differs from `apply` in
    three things only, each done first and each anchored to one function or
    row:

    - a member this command removed (*drop_members*) loses its rows and
      the wrappers only they reach (`_docsync.drop_bindings`), where
      `apply` would take them for the author's;
    - a constructor whose keyword arguments the manifest moved is replaced
      whole from *reference*, and named (gh-2827): the verb that moved them
      is jm's, so the old kwlist under any body would bind the wrong
      variables;
    - a name the fragment already binds for another call, a view's
      signature override or a replaced built-in (`_reglued_members`), has
      its wrapper and its table row taken from *reference* (gh-1012,
      gh-1951).

    Parameters
    ----------
    cfg : dict
        The project manifest.
    ctx : dict
        The fragment's component context.
    rel : str
        The fragment's project-relative path, for the messages.
    existing : str
        The fragment on disk.
    reference : str
        A fresh render of the fragment.
    fb : str
        The fragment rendered from the fallback context.
    drop_members : frozenset of str
        The members this command removed from the manifest.
    released_conditions : frozenset of str
        The warning conditions this command released (gh-2827).
    held : bool, optional
        jm may not write the fragment (`status_allow`).

    Returns
    -------
    str
        The updated fragment.
    """
    from . import _docsync

    text = _docsync.drop_bindings(existing, reference, drop_members)
    ref_funcs = _extract_c_function_bodies(reference)
    forced: "dict[str, str]" = {}
    _kw = _docsync.init_kwargs_drift(text, reference)[3]
    if _kw:
        _init = f"{ctx['ComponentW']}_init"
        if _init in ref_funcs:
            forced[_init] = ref_funcs[_init]
            print(
                f"  update  {rel}: constructor re-rendered whole, its "
                f"keyword arguments changed [{_kw}]; any edit made inside "
                "it was replaced"
            )
        # The class docstring's Parameters and Examples document those
        # arguments, so a block that is jm's but for them moves with them.
        text, _doc = _docsync.refresh_constructor_doc(text, reference)
        if _doc:
            print(f"  update  {rel}: class docstring's Parameters/Examples")
    reglued = _reglued_members(cfg, ctx)
    for m in reglued:
        wrapper = f"{ctx['ComponentW']}_{m}"
        if wrapper in ref_funcs:
            forced[wrapper] = ref_funcs[wrapper]
    text = _docsync.replace_method_rows(text, reference, reglued)
    if forced:
        text = replace_functions(text, forced)
    return _docsync.reconcile_fragment(
        cfg,
        ctx,
        rel,
        text,
        reference,
        fb,
        released_conditions=released_conditions,
        held=held,
    )


def _core_include_dirs(
    own: "list[str]", module_dirs: "list[str]"
) -> "list[str]":
    """The include directories a module object's core is given: its own,
    then its module's (gh-531).

    gh-2955: one answer for the creation render and the module rebuild. The
    rebuild wrote a collocated object's core with the module's alone, so the
    object's own ``extra_include_dirs`` reached no line at all.

    >>> _core_include_dirs(["a", "m"], ["m", "n"])
    ['a', 'm', 'n']
    """
    return list(own) + [d for d in module_dirs if d not in own]


def _regenerate_module_now(
    root: Path,
    cfg: dict,
    module: str,
    pkg: str,
    drop_members: "frozenset[str]" = frozenset(),
    released_conditions: "frozenset[str]" = frozenset(),
    *,
    report: bool = True,
) -> None:
    """Regenerate module_ext.c, module CMakeLists, and subpackage __init__.

    *report* as in `_regenerate_module`.
    """

    def _put(path: Path, content: str, verb: str = "create") -> None:
        # gh-2116: every file this writes asks the one predicate, "may jm
        # write this file of the module now?" -- not in a `no_generate`
        # module, and not over a file `status_allow` names (gh-2843).
        if C.may_write_module_file(cfg, module, root, path):
            _write(path, content, verb)
        elif not C.is_no_generate_module(cfg, module):
            kept(path)

    object_names = C.module_objects(cfg, module)
    # cname drives the flat native dir / file prefixes; leaf is the .so basename;
    # pypath is the nested Python dir. For a flat module all three equal
    # `module` (zero churn).
    mp = C.module_paths(module)
    cname = mp.cname
    # gh-1949: the object whose directory IS the module's -- named for the
    # cname, never the leaf (an object `filters` in `dsp.filters` lives in
    # native/src/filters/, a directory of its own).
    collocated = C.collocated_object(cfg, module)
    Module = _to_title(cname)
    # gh-523: `package` redirects every Python-side artifact (.so output dir,
    # .pyi, __init__ re-exports, tests/, benchmarks/) into a sibling package;
    # unset it collapses to the module's own pypath, so nothing changes.
    #
    # Spelled inline ON PURPOSE, the one place outside
    # `C.module_package_resolved` that may (gh-2065): the `__init__.py`
    # re-exports written here are the independent oracle gh-2054's gate
    # checks every generated import path against. Through the owner, a
    # wrong answer would put the re-exports where the imports look, and the
    # gate would pass on a tree that does not import.
    out_pkg = C.module_package(cfg, module) or mp.pypath

    comp_ctxs = build_component_ctxs(root, cfg, module, pkg)

    # gh-1270: a doc-only sibling of gh-1268's shape refusal. Two records
    # under one name that AGREE on shape are safely aliased (gh-1268) rather
    # than refused — but the one that loses the alias also loses whichever
    # doc it declared, silently, since nothing ever builds a type from its
    # descriptor. Walked over the WHOLE module's registrations, the same
    # scope `record_registration_c` resolves names in, so a parent+view or
    # two sibling objects sharing a name are both covered, not just one
    # object's own methods.
    # gh-2755: a module function's record is in the same namespace.
    fn_records = _record.function_registrations(
        C.resolved_functions(cfg, module),
        _load_module_doc_blocks(root, module),
    )
    for _msg in _record.doc_conflict(
        [r for ctx in comp_ctxs for r in ctx.get("record_registrations", [])]
        + fn_records
    ):
        _report.warn(_msg)

    # Per-object fragment files (<module>_ext_<comp>.c).
    # Each fragment is preserved independently: body-preservation reads from
    # the existing fragment when present, or from the old monolithic ext.c
    # when migrating from a pre-split layout.  Only functions whose names
    # appear in the freshly rendered template survive (no cross-contamination).
    functions = C.resolved_functions(cfg, module)  # gh-2889
    ext_dir = INC.src_path(root, cname, cfg)
    ext_c_path = ext_dir / f"{cname}_ext.c"

    # Load migration source once: existing monolith bodies (used as fallback
    # when a fragment file does not yet exist).
    monolith_bodies: dict[str, str] = {}
    if ext_c_path.exists() and comp_ctxs:
        raw = ext_c_path.read_text(encoding="utf-8")
        # Only treat the file as a migration source when it is a monolith
        # (i.e. it does not yet contain #include lines for fragments).
        first_frag = INC.fragment_name(cname, comp_ctxs[0]["component"])
        if first_frag not in raw:
            # gh-2948: its bodies land beside the new tables, so they
            # follow the rename first, as a kept fragment's do.
            raw, _ = _enumc.migrate(raw, module_enum_c(comp_ctxs))
            # ...and are refused, or settled, as a kept fragment's are. A
            # `generated` object's are rendered afresh below.
            from . import _docsync as _kept

            _unit = module_enum_c(
                [
                    c
                    for c in comp_ctxs
                    if c.get("fragment_kind") != C.FRAGMENT_GENERATED
                ]
            )
            _blocked = _kept.enum_blockers(raw, _unit)
            if _blocked:
                _rel = ext_c_path.relative_to(root).as_posix()
                C._refuse(
                    [f"{_rel}: {_b}" for _b in _blocked]
                    + [_kept.ENUM_KEPT_FIX]
                )
            raw = _kept.refresh_enum_tables(raw, _unit)[0]
            monolith_bodies = _extract_c_function_bodies(raw)

    _fallback: "dict[str, dict] | None" = None
    for ctx in comp_ctxs:
        # gh-504: a view fragment is keyed on its frag_id (lowercased
        # class_name), not the shared parent component, so it doesn't overwrite
        # the parent's fragment. Real objects have frag_id == component.
        comp = ctx.get("frag_id", ctx["component"])
        frag_path = ext_dir / INC.fragment_name(cname, comp)
        # Prefer bodies from the existing fragment; fall back to the monolith
        # during migration (only matching function names will be spliced in).
        existing_frag = (
            frag_path.read_text(encoding="utf-8")
            if frag_path.exists()
            else None
        )
        if existing_frag is not None:
            # gh-2948: the kept file's enum names follow the render before
            # anything reads it. One jm cannot parse included, since the
            # aggregator publishes its tables by name; and a `generated`
            # one, whose older lookups would otherwise be carried over as
            # hand-added functions.
            renamed, _names = _enumc.migrate(
                existing_frag, module_enum_c(comp_ctxs)
            )
            if _names and C.may_write_module_file(
                cfg, module, root, frag_path
            ):
                existing_frag = renamed
                _put(frag_path, renamed, "update")
            preserved = _extract_c_function_bodies(existing_frag)
            # gh-770: an empty extraction is not the same fact as an empty
            # file, and conflating them is what destroyed hand-written C for
            # every project whose formatter puts a space before the paren.
            # Refuse rather than overwrite: the fragment does not gain this
            # command's member, which is visible and recoverable, instead of
            # losing bodies that exist nowhere else, which is neither.
            from . import _docsync as _ds

            if not preserved and _ds.extraction_failed(existing_frag):
                print(
                    f"warning: {frag_path}: jm cannot parse the function\n"
                    "  definitions in this fragment, so it will not rewrite "
                    "it — anything\n  hand-written in it would be lost. The "
                    "binding for this change was NOT\n  added. Please report "
                    "the file's formatting (jm-770).",
                    file=sys.stderr,
                )
                continue
        else:
            preserved = monolith_bodies
        frag = R.render_module_ext_fragment(ctx)
        # gh-2918: a kept fragment is the author's file, so a verb updates it
        # in place -- through `jm apply`'s own reconcile -- rather than
        # re-rendering it and carrying back what it can name. The render
        # path restored bodies by name and transplanted hand-added bindings,
        # so whatever else the author wrote there (a static helper, a
        # comment, a #define, a typedef) was dropped by every member verb.
        if (
            existing_frag is not None
            and ctx.get("fragment_kind") != C.FRAGMENT_GENERATED
        ):
            if _fallback is None:
                _fallback = {
                    c.get("frag_id", c["component"]): c
                    for c in build_component_ctxs(
                        root, cfg, module, pkg, force_fallback=True
                    )
                }
            _reference = frag
            frag = _fragment_in_place(
                cfg,
                ctx,
                frag_path.relative_to(root).as_posix(),
                existing_frag,
                _reference,
                R.render_module_ext_fragment(_fallback[comp]),
                drop_members,
                released_conditions,
                held=not C.may_write_module_file(cfg, module, root, frag_path),
            )
            _put(frag_path, frag, "update")
            # gh-3011: of the file as it is now -- the author's still,
            # where `_put` may not write it.
            if report:
                from . import _docsync

                _docsync.warn_fragment_drift(
                    frag_path.relative_to(root).as_posix(),
                    frag_path.read_text(encoding="utf-8"),
                    _reference,
                )
            continue
        if preserved:
            # gh-541 / gh-2055 / gh-2187: functions that are jm's glue for
            # the OLD manifest, not the author's -- see jm_owned_functions.
            # The struct here is the render's, so a parking teardown always
            # finds its field.
            _force = jm_owned_functions(
                cfg, ctx, frag, kept=preserved, into=frag
            )
            # gh-1012, gh-1951: and the wrappers a verb re-glues.
            _force += tuple(
                f"{ctx['ComponentW']}_{m}" for m in _reglued_members(cfg, ctx)
            )
            # gh-2948: nor, in a `generated` fragment, any function naming
            # an enum. It is what `apply` renders, and an old body (jm's own
            # lookups among them) reads the new tables with old bounds. A
            # monolith's bodies are the author's, and were settled above.
            if ctx.get("fragment_kind") == C.FRAGMENT_GENERATED:
                from . import _docsync as _ds

                _tables = _enumc.jm_tables(
                    _ds._file_scope_decls(existing_frag or ""),
                    _ds._file_scope_decls(frag),
                )
                _force += tuple(
                    fn
                    for fn, body in preserved.items()
                    if fn.startswith("_enum")
                    or _enumc.tables_used(body, _tables)
                    or "_enum_index" in body
                )
            frag = _restore_c_function_bodies(
                frag, preserved, force_regen=_force
            )
        if existing_frag is not None:
            # gh-770: _restore_c_function_bodies only ever *replaces* a body
            # whose name the fresh render also has, so a hand-ADDED binding —
            # one the manifest cannot express, which is the whole reason these
            # fragments are sacred — was written away here. Carry it, and its
            # PyMethodDef/PyGetSetDef row, into the render.
            from . import _docsync

            frag = _docsync.transplant_hand_written(
                existing_frag, frag, drop_members
            )
        _put(frag_path, frag, "update" if frag_path.exists() else "create")

    extra_files = _module_extra_files(root, cname, comp_ctxs, cfg)

    # Aggregator (<module>_ext.c) — always overwritten; extra files wired in.
    _put(
        ext_c_path,
        render_module_ext_c(
            root, cfg, module, pkg, comp_ctxs, functions, extra_files
        ),
        "update",
    )

    # Module CMakeLists
    object_list = ", ".join(ctx["Component"] for ctx in comp_ctxs)
    # Comment built here so a functions-only module (empty object list) doesn't
    # render a trailing space (cmake-lint C0303).
    module_comment = f"{module} Python module" + (
        f" — aggregates: {object_list}" if object_list else ""
    )
    # Each non-inline module-level function lives in its own sacred
    # <fn>.c (inline ones live entirely in the header).  Those sources are
    # compiled into the module's OBJECT library alongside <mod>_core.c.
    # gh-247: in functions-in-core mode every function body lives in
    # <module>_core.c, so there are no per-function .c sources to list.
    if C.functions_in_core(cfg, module):
        fn_srcs = []
    else:
        fn_srcs = [
            f"{fn['name']}.c"
            for fn in functions
            if not truthy(fn.get("inline"))
        ]
    core_srcs = " ".join([f"{cname}_core.c", *fn_srcs])
    # Collocated case: when an object shares the module name (e.g. module="fft",
    # object="fft"), CMAKE_LISTS_OBJECT_CORE is prepended and already defines
    # <mod>_core; the function sources are appended to that library below.
    # Non-collocated: we define <mod>_core separately so that module-level
    # functions are compiled and linked in.
    # A collocated object shares the module's cname (e.g. module "a.fft",
    # object "a_fft"): CMAKE_LISTS_OBJECT_CORE already defines <cname>_core.
    has_collocated = collocated is not None
    extra_inc_dirs = C.extra_include_dirs(cfg, module)
    inc_dirs_extra = (
        "\n    " + "\n    ".join(extra_inc_dirs) if extra_inc_dirs else ""
    )
    if has_collocated:
        # <mod>_core is the collocated object's OBJECT lib; it's already in
        # object_names so it will appear in object_core_libs below.
        module_core_lib_block = ""
        libs_parts = [f"{obj}_core" for obj in object_names]
    else:
        # Module-only OBJECT lib (no collocated object). Use PUBLIC for the
        # include dirs so any extra include dirs propagate transitively to
        # the Python extension when it links against {module}_core.
        module_core_lib_block = (
            f"add_library({cname}_core OBJECT {core_srcs})\n"
            f"target_include_directories({cname}_core PUBLIC"
            f" {INC.CMAKE_INC}{inc_dirs_extra})\n\n"
        )
        libs_parts = [f"{cname}_core"] + [
            f"{obj}_core" for obj in object_names
        ]
    extra_libs = C.extra_link_libs(cfg, module)
    # gh-160: each aggregated object's own extra_link_libs must be linked
    # DIRECTLY onto the module's Python extension. CMake does not pull a
    # PUBLIC-linked OBJECT lib's objects transitively through another OBJECT
    # lib into the final .so, so a cross-module dep like ["obj_a_core"] on a
    # member object would otherwise be missing → ImportError: undefined symbol.
    # gh-225: a member object's `depends_on = [{name="dep", link=true}]` adds
    # the dependency's `<dep>_core` to the module .so link line too, alongside
    # its own extra_link_libs — same direct-link rationale as gh-160.
    # gh-280: flatten each member's link=true closure so the .so pulls in every
    # transitively-composed core, not just the directly-declared ones.
    # gh-2516: a view registered here over another module's object calls
    # that object's core by name, so the core -- and, through the same walk
    # every member gets below, everything it links -- reaches this .so too.
    _view_parents = C.view_parents(cfg, module)
    libs_parts += [
        f"{p}_core" for p in _view_parents if f"{p}_core" not in libs_parts
    ]
    _seen = set(libs_parts) | set(extra_libs)
    for _obj in object_names + _view_parents:
        for _lib in C.component_extra_link_libs(
            cfg, _obj
        ) + C.transitive_dep_cores(
            cfg, C.depends_on_raw(cfg, _obj), link_only=True
        ):
            if _lib not in _seen:
                _seen.add(_lib)
                libs_parts.append(_lib)
    # gh-1061: the module's OWN test/bench targets (gh-1034) need the same
    # dependencies its .so gets. Derived from `libs_parts` and `extra_libs`
    # here rather than recomputed at the call site, because a second walk of
    # `depends_on` closures is exactly the peer implementation that drifts —
    # and this list IS the .so link line, so the two cannot disagree.
    _module_dep_libs = [
        lib for lib in [*libs_parts, *extra_libs] if lib != f"{cname}_core"
    ]
    # gh-2955: its `test_only` ones, on the test and benchmark alone.
    # A module with a collocated object has no pair of its own: the object
    # claims `test_<cname>_core` and `bench_<cname>_core` (`_taken` below),
    # so those link `_colib_block` and this list reaches no target.
    _module_test_libs = C.test_only_libs(C.module_link_entries(cfg, module))
    _module_dep_libs += [
        lib for lib in _module_test_libs if lib not in _module_dep_libs
    ]
    object_core_libs = "\n    ".join(libs_parts)
    extra_link_libs_block = (
        "\n    ".join(extra_libs) + "\n    " if extra_libs else ""
    )
    # Collect varargs binding .c files from every class this module
    # registers: its objects AND its views, a view's own and one over
    # another module's object (gh-1951: a view's file was never listed, so
    # its function was undefined at import). These compile into the Python
    # DSO (not the OBJECT lib) because they use Python.h.  Paths are
    # relative to the module CMakeLists location; a view shares its
    # parent's files, listed once.
    _varargs_srcs: list[str] = []
    for _ctx_ in comp_ctxs:
        _obj = _ctx_["component"]
        for _bf in _ctx_.get("varargs_binding_files", []):
            _rel = posixpath.relpath(
                INC.src_rel(_obj, _bf, cfg), INC.src_dir(cname, cfg)
            )
            if _rel not in _varargs_srcs:
                _varargs_srcs.append(_rel)
    extra_ext_sources = "".join(f" {f}" for f in _varargs_srcs)

    cmake_ctx = {
        # Nested-module slots (module=cname, module_pypath, module_output_name);
        # flat modules collapse these to today's values. gh-523: `package`
        # overrides module_pypath so LIBRARY_OUTPUT_DIRECTORY points at the
        # sibling package the .so is meant to land in.
        **Ctx.make_module_ctx(
            module,
            pkg,
            C.module_package_resolved(cfg, module),
            C.module_doc(cfg, module),
        ),
        "Module": Module,
        "object_list": object_list,
        "module_comment": module_comment,
        "object_core_libs": object_core_libs,
        "module_core_lib_block": module_core_lib_block,
        "module_python_guard": _modplatforms.cmake_guard(cfg, module),
        "extra_link_libs_block": extra_link_libs_block,
        "extra_include_dirs_block": inc_dirs_extra,
        "extra_ext_sources": extra_ext_sources,
    }
    # Collocated objects share the same CMakeLists file as the module itself;
    # their OBJECT library cmake is prepended before CMAKE_LISTS_MODULE.
    # Migration: if a legacy _methods.c exists on disk, preserve it in the
    # CMakeLists so old projects don't break on regen.  New projects never
    # have _methods.c — stubs go in _core.c.
    collocated_cmake = ""
    for obj, ctx_ in zip(object_names, comp_ctxs):
        if obj == collocated:
            # gh-132: inject the module-level extra_link_libs_block so that
            # the collocated object's test/bench targets link against the
            # same extra libraries as the Python extension.
            # gh-254: a collocated object whose <obj>_core.c COMPOSES a sibling
            # core needs that <dep>_core directly on its OWN test/bench links
            # too — not just the module .so. The .so link (object_core_libs)
            # already carries link=true deps; here we make link=true *additive*
            # rather than a move by also linking every depends_on core onto
            # test_<obj>_core / bench_<obj>_core (which link <obj>_core, whose
            # .c calls the dep's symbols). OBJECT-lib PUBLIC deps don't
            # propagate to a final target (gh-160), so the link must be direct
            # on the test/bench targets, exactly as the create path does for
            # non-collocated objects. Mirror that `_dep_cores` normalisation so
            # a bare `lo_core` entry doesn't become `lo_core_core`. gh-280: the
            # closure is flattened so a collocated object also need only declare
            # its direct deps.
            _obj_dep_cores = C.transitive_dep_cores(
                cfg, C.depends_on_raw(cfg, obj)
            )
            # gh-2955: and the object's OWN `extra_link_libs`, which
            # reached the extension alone: its core, test, benchmark and
            # `lib<pkg>` had the module's and not the object's.
            _shipped = list(extra_libs)
            _shipped += [
                _l
                for _l in C.component_extra_link_libs(cfg, obj)
                if _l not in _shipped
            ]
            _colib: list[str] = []
            for _l in _shipped + _obj_dep_cores:
                if _l not in _colib:
                    _colib.append(_l)
            # gh-537: the two consumers below want DIFFERENT sets. test/bench
            # (_colib_block, below) link every declared dep including test-only
            # ones — that is what a test-only dep is for. The core's PUBLIC link
            # must not, or the dependency propagates straight back into the
            # Python extension and ships after all, which is the bug.
            _test_only_cores = C.test_only_dep_cores(
                cfg, C.depends_on_raw(cfg, obj)
            )
            _core_pub = [c for c in _colib if c not in _test_only_cores]
            # gh-2955: after the public line is taken, so a `test_only`
            # library of the module's or the object's own reaches the test
            # and benchmark and nothing else.
            for _l in _module_test_libs + C.test_only_libs(
                C.component_link_entries(cfg, obj)
            ):
                if _l not in _colib:
                    _colib.append(_l)
            _colib_block = "\n    ".join(_colib) + "\n    " if _colib else ""
            # gh-160: also PUBLIC-link them onto the collocated OBJECT lib so
            # the deps propagate transitively to the Python extension. The
            # `jm object` path sets extra_link_on_object_core (run()); apply
            # rebuilds the collocated CMakeLists here, so it must set it too —
            # otherwise the `<<extra_link_on_object_core>>` placeholder leaks
            # into the generated CMakeLists and breaks the build.
            # gh-1432: the keyword follows the library KIND, through the
            # one emitter that decides it beside `component_core_decl`.
            extra_link_on_object_core = R.core_link_c(
                obj, _core_pub, C.is_header_only(cfg, obj), include=False
            ) + W.combined_link_c(
                _shipped,
                C.is_header_only(cfg, obj),
                frozenset(W.declared_cores(_DOC_ROOT_OVERRIDE or root)),
            )
            # gh-531: the module's extra_include_dirs reach the module's own
            # core and the .so, but never reached a COLLOCATED object's core —
            # so a core whose .c/.h includes a vendored header (cJSON.h) could
            # not compile, and the only way out was reshaping the project. They
            # are PUBLIC so test/bench inherit them transitively too.
            # gh-2955: and the object's own.
            _coinc = _core_include_dirs(
                C.component_extra_include_dirs(cfg, obj),
                C.extra_include_dirs(cfg, module),
            )
            extra_include_dirs_on_object_core = R.core_link_c(
                obj, _coinc, C.is_header_only(cfg, obj), include=True
            )
            ctx_cmake = {
                **ctx_,
                "extra_link_libs_block": _colib_block,
                "extra_link_on_object_core": extra_link_on_object_core,
                "extra_include_dirs_on_object_core": (
                    extra_include_dirs_on_object_core
                ),
                # gh-1311: OBJECT, or INTERFACE when the core is header-only.
                "object_core_decl": R.object_core_decl(
                    obj, C.is_header_only(cfg, obj)
                ),
            }
            obj_cmake = R.render(R.CMAKE_LISTS_OBJECT_CORE, ctx_cmake)
            # Append the collocated object's extra sources: a legacy
            # _methods.c (migration) plus every module-level function .c.
            extra_srcs = []
            methods_c = INC.src_path(root, obj, cfg) / f"{obj}_methods.c"
            if methods_c.exists():
                extra_srcs.append(f"{obj}_methods.c")
            extra_srcs.extend(fn_srcs)
            if extra_srcs:
                old_lib = f"add_library({obj}_core OBJECT {obj}_core.c)"
                new_lib = (
                    f"add_library({obj}_core OBJECT "
                    + " ".join([f"{obj}_core.c", *extra_srcs])
                    + ")"
                )
                obj_cmake = obj_cmake.replace(old_lib, new_lib)
            collocated_cmake += obj_cmake
    # gh-1034: the C test + benchmark targets for a module that declares free
    # functions. jm generates and owns that module's C; before this it
    # generated no test and no benchmark for it, and no target for either, so
    # every consumer hand-registered both in its root CMakeLists.
    _fns = C.resolved_functions(cfg, module)  # gh-2889
    # gh-1046: what the PROJECT declares in its own root CMakeLists, read from
    # the real tree — under `apply` this runs against a pristine temp scaffold
    # that has none of the project's hand-written CMake, so asking `root` would
    # find nothing and re-emit the colliding target on every apply. Same
    # override, and the same reason, as the sacred-header lookup above.
    # gh-1055: what the PROJECT claims, and what this module's OWN objects
    # already emit. A collocated module-object -- the one named for the
    # module's cname -- writes `test_<obj>_core` into the very
    # same CMakeLists this module writes to, so gh-1034's identically-named
    # module pair is a second `add_executable` with one name in one file and
    # cmake refuses to configure at all.
    _project_taken = _targets.declared_in_cmake(_DOC_ROOT_OVERRIDE or root)
    _taken = _project_taken | _targets.object_pair_names(
        C.module_objects(cfg, module)
    )
    # Only the project's claims are worth reporting. jm declining to collide
    # with itself is not news to the author, and reporting it would fire on
    # every collocated module-object.
    _skipped = sorted(
        n
        for n in (f"test_{cname}_core", f"bench_{cname}_core")
        if n in _project_taken
    )
    cmake_ctx = {
        **cmake_ctx,
        "module_targets_block": R.module_targets_block(
            cname, bool(_fns), _taken, _module_dep_libs, owner=root
        ),
    }
    if _fns and _skipped:
        # Never silent: "jm generates this now" and "your build still uses
        # your copy" are otherwise indistinguishable, which is the gh-806 /
        # gh-1033 shape — a stand-down that reads as a clean result.
        #
        # Through `_report` rather than `print`, because `apply` replays into
        # a temp tree under `redirect_stdout` and a printed line would be
        # swallowed on the one command most likely to hit this. Advisory, not
        # gating: the project deliberately owns the target, so `jm status
        # --check` has nothing to fail on.
        _them = "them" if len(_skipped) > 1 else "it"
        _lines = "those lines" if len(_skipped) > 1 else "that line"
        _report.warn(
            f"{', '.join(_skipped)} already declared in your "
            f"CMakeLists.txt, so jm left {_them} to you — a CMake target "
            f"name is global and a second one does not configure. Delete "
            f"{_lines} to let jm own the target instead (gh-1034)."
        )
    module_cmake = INC.src_path(root, cname, cfg) / "CMakeLists.txt"
    module_cmake_text = R.with_extra_cmake(
        collocated_cmake + R.render(R.CMAKE_LISTS_MODULE, cmake_ctx),
        cname,
    )
    # gh-2114: the module's own file is rewritten whole, so ask what `apply`
    # asks of it first -- refuse to erase an author OBJECT library, warn of
    # any other statement dropped.
    from ._apply import ask_before_rewriting_cmake

    ask_before_rewriting_cmake(
        root, cfg, module_cmake, module_cmake_text, _report.running_verb()
    )
    _put(module_cmake, module_cmake_text, "update")
    if _fns:
        _write_module_test_and_bench(root, cname, _fns)
    # gh-981: reconcile the module's combined-library wiring against the file
    # just written. This is the self-heal for a project scaffolded before the
    # module path emitted any — `jm function`, `jm method`, `jm object
    # --module` and `jm view` all land here, so the first command to touch such
    # a module fixes it without waiting for `jm apply`. Idempotent, and the
    # cores are read back out of the CMakeLists, so a module that has just lost
    # its last core (a collocated object took over the `add_library`) adds
    # nothing. Whole-module removal never reaches this function — it deletes the
    # directory and calls `_strip_cmake_module` instead — so this cannot
    # resurrect wiring a removal stripped. gh-2906: the root CMakeLists
    # through the one write guard, as `apply` splices it.
    from ._apply import holding

    with holding(cfg, root, [root / "CMakeLists.txt"], module=module):
        _splice_cmake_component(
            root,
            pkg,
            cname,
            component_core_libs(root, cname, cfg),
            sentinel=MODULES_SENTINEL,
            owner=cfg,
        )

    # Subpackage __init__.py — merge new exports into existing file so that
    # user-written wrapper classes and docstrings are not destroyed.
    Components = [ctx["Component"] for ctx in comp_ctxs]
    fn_names = [f["name"] for f in functions]
    # gh-1264: a single=true method's record class. jm now creates AND
    # registers the type on the C extension itself (`record_registrations`,
    # threaded from `make_methods_ctx`) — but the subpackage `__init__.py`
    # re-exports only what it is TOLD is public, so without this the type
    # was reachable as `pkg.mod.mod.X` (the raw extension) and not
    # `pkg.mod.X`, the path the `.pyi` and `record_module` both advertise.
    # gh-1268: `record_registrations` now lists EVERY record method rather
    # than the first per public name, so a view sharing its parent's record
    # names it twice here. Deliberately not deduplicated: the export merge
    # below already collapses repeats (measured — removing a dedupe here
    # changes neither the fresh render nor the merge), and a second one would
    # be a check written twice.
    record_names = [
        reg.name
        for ctx in comp_ctxs
        for reg in ctx.get("record_registrations", [])
    ] + [reg.name for reg in fn_records]
    # gh-342: extra_types are names jm itself emits into the `from .<module>
    # import …` line (types from a hand-written sibling compiled into the same
    # .so). They must be in the keep-set or the gh-329 prune strips them from
    # both the import and __all__ (data loss of declared public types).
    # gh-2372: each enum the extension publishes (gh-2344) is a module
    # attribute the `.pyi` declares, and users import from the package, so it
    # is re-exported like a record type -- the same filtered list the
    # aggregator publishes, never a second reading of the manifest.
    enum_names = [
        e["py"]
        for e in _enumc.module_publication(
            ctx["enum_publish_entries"]
            for ctx in _fragment_enum_ctxs(root, mp.cname, comp_ctxs)
        )
    ]
    all_exports = (
        Components
        + record_names
        + enum_names
        + fn_names
        + list(C.extra_types(cfg, module))
    )
    reexports = C.module_reexports(cfg, module)
    # Nested module: ensure the intermediate packages exist, then write under
    # the nested pypath (or the gh-523 `package` destination).
    ensure_parent_packages(root, pkg, mp, out_pkg)
    pkg_module_dir = root / "src" / pkg / out_pkg
    init_path = pkg_module_dir / "__init__.py"
    existed = init_path.exists()
    # Fresh scaffold: the template with no exports, which the merge below
    # fills -- the one path for a module with members and one without
    # (gh-2070). With none, the merge writes no import line, since an empty
    # `from .<leaf> import` is a SyntaxError.
    base = R.render(
        R.MODULE_INIT_PY_EMPTY,
        Ctx.make_module_ctx(
            module,
            pkg,
            C.module_package_resolved(cfg, module),
            C.module_doc(cfg, module),
        ),
    )
    # gh-2514: an older jm wrote a long header comment on one line; it is
    # wrapped in place.
    if existed:
        base = rewrap_comments(init_path.read_text(encoding="utf-8"), base)
    # The import line in __init__.py is `from .<leaf> import ...`, so the merge
    # must match/emit against the leaf, not the dotted id.
    merged = _merge_module_init(
        base,
        mp.leaf,
        all_exports,
        reexports,
        siblings=package_siblings(cfg, module),
        platforms=_modplatforms.init_platforms(cfg, module),
    )
    # gh-695: and the module docstring, which the template above only supplies
    # on the create path — so a module that gained a `doc` after scaffolding
    # never got one on the surface users import.
    merged = _merge_module_docstring(
        merged,
        Ctx.make_module_ctx(
            module,
            pkg,
            C.module_package_resolved(cfg, module),
            C.module_doc(cfg, module),
        )["module_docstring_py"],
    )
    _put(init_path, merged, "update" if existed else "create")

    # Type stubs — regenerated in full every time the module changes.
    pyi_path = pkg_module_dir / f"{mp.leaf}.pyi"
    old_pyi = pyi_path.read_text(encoding="utf-8") if pyi_path.exists() else ""
    new_pyi = S.make_module_pyi(cfg, module, root)
    # gh-428: preserve any manual_stub method's hand-written text across
    # the otherwise-blind regen above.
    _put(
        pyi_path,
        S._splice_manual_stub_bodies(cfg, old_pyi, new_pyi, path=pyi_path),
        "update",
    )
    # gh-1361: every member's link-check table, from the fragments just
    # written.
    # gh-1984: and every member's element contract (gh-1404), as `apply`
    # writes it. Here and not in `jm method`, because every verb that
    # changes a module member re-renders the module through this function:
    # declaring the second face of a pair brings the contract into being,
    # and without this `status --check` reported it MISSING on the tree
    # `jm method` had just written, until an `apply`.
    from . import _invariants
    from . import _linkcheck

    for _obj in C.module_objects(cfg, module):
        _linkcheck.write_held(root, cfg, _obj)
        _invariants.sync(root, cfg, _obj, pkg)
    # gh-2516: a parent's link-check table reads every fragment calling its
    # core, and this module's views over another module's object are among
    # them -- written just now, after the parent's module wrote its table.
    for _obj in C.view_parents(cfg, module):
        _linkcheck.write_held(root, cfg, _obj)


class _Item(NamedTuple):
    """One file-scope item of C text (:func:`_top_level_items`)."""

    kind: str
    text: str
    names: frozenset


#: Preprocessor lines that are a header's frame, not its content: the
#: include guard and the ``extern "C"`` wrapper. Never carried, never lost.
_FRAME_PP = re.compile(
    r"#\s*(?:ifndef\s+\w+_H|define\s+\w+_H|endif\b.*|ifdef\s+__cplusplus)\s*$"
)


def _top_level_items(text: str) -> "list[_Item]":
    r"""The file-scope items of C *text*, in order, each with the names it
    declares (:func:`_csym.declared`) and the comment directly above it.

    gh-2843. Merging a render into an author's file has to move whole
    items: a function's definition with its body, a prototype with its
    Doxygen block, a ``typedef``, an ``#include``. Line by line it could
    not tell the object's own struct (which the render replaces) from the
    author's macro (which is carried). Structure is read from the
    comment- and string-blind :func:`_docsync._code_mask`: an item ends at
    a file-scope ``;``, at the ``}`` closing a function body, or at the end
    of a preprocessor line, and an ``extern "C" { ... }`` block is
    transparent. :func:`_extract_c_function_bodies` reads only the house
    style and skips a one-line signature on purpose, so the generated
    ``void <stem>_steps(`` was invisible to it.

    Kinds: ``def`` (a function definition), ``decl`` (any other ``;``
    item: a prototype, a typedef, a global), ``include``, ``macro`` (a
    ``#define`` or ``#undef``), ``frame`` (:data:`_FRAME_PP`) and ``cond``
    (any other directive, which cannot move without what it guards).

    >>> [(i.kind, sorted(i.names)) for i in _top_level_items(
    ...     '#ifndef P_H\n#define P_H\n#include <x.h>\n'
    ...     'extern "C" {\n/** doc */\nint f(int a);\n'
    ...     'void g(int a,\n       int b) { (void)a; }\n}\n'
    ...     'typedef struct { int (*cb)(void); } t;\n#endif /* P_H */\n'
    ... )]  # doctest: +NORMALIZE_WHITESPACE
    [('frame', ['P_H']), ('frame', ['P_H']), ('include', []), ('decl', ['f']),
     ('def', ['g']), ('decl', ['t']), ('frame', [])]
    >>> _top_level_items('/** doc */\nint f(int a);\n')[0].text
    '/** doc */\nint f(int a);'
    """
    from ._docsync import _code_mask

    mask = _code_mask(text)
    items: "list[_Item]" = []
    depth = start = i = extern = 0

    def emit(kind: str, end: int) -> None:
        body = text[start:end].strip()
        if body:
            items.append(_Item(kind, body, frozenset(CSYM.declared(body))))

    while i < len(mask):
        c = mask[i]
        line_start = mask.rfind("\n", 0, i) + 1
        if depth == 0 and c == "#" and not mask[line_start:i].strip():
            j = i
            while (j := mask.find("\n", j)) != -1 and mask[j - 1] == "\\":
                j += 1
            end = len(mask) if j == -1 else j
            line = text[i:end].strip()
            if _FRAME_PP.match(line):
                kind = "frame"
            elif line.startswith("#include"):
                kind = "include"
            elif re.match(r"#\s*(?:define|undef)\b", line):
                kind = "macro"
            else:
                kind = "cond"
            items.append(_Item(kind, line, frozenset(CSYM.declared(line))))
            i = start = end + 1
            continue
        if (
            c == "{"
            and depth == 0
            and re.search(r"\bextern\s*\"\s*\"\s*$", mask[start:i])
        ):
            extern += 1
            start = i + 1
        elif c == "}" and depth == 0 and extern:
            extern -= 1
            start = i + 1
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                head = mask[start : mask.index("{", start)].rstrip()
                if head.endswith(")"):
                    emit("def", i + 1)
                    start = i + 1
        elif c == ";" and depth == 0:
            emit("decl", i + 1)
            start = i + 1
        i += 1
    return items


def _top_level_definitions(text: str) -> "dict[str, str]":
    """Every function *text* defines at file scope, by name, with its text
    (:func:`_top_level_items`)."""
    return {
        n: it.text
        for it in _top_level_items(text)
        if it.kind == "def"
        for n in it.names
    }


def _signature(definition: str) -> "tuple[tuple[str, ...], ...]":
    r"""A definition's signature as the compiler reads it: its return type
    and its parameter TYPES, as C tokens -- not the parameter names, and
    not the layout.

    One line or two, ``T *f(`` or ``T * f(`` or ``T*\nf(``: a formatter's
    choice (LLVM and Google styles join the type to the name) is not a
    different signature, and nor is a parameter the author renamed (with
    its body). A changed type is.

    >>> _signature("p_t *\np_create(double gain)\n{}") == _signature(
    ...     "p_t * p_create(double  g) {}")
    True
    >>> _signature("int f(int a) {}") == _signature("int f(long a) {}")
    False
    >>> _signature("void f(const float *x, size_t n) {}")
    (('void',), ('const', 'float', '*'), ('size_t',))
    """
    from ._docsync import _code_mask

    head = _code_mask(definition)
    toks = re.findall(r"\w+|[^\s\w]", head[: head.index("{")])
    close = len(toks) - 1 - toks[::-1].index(")")
    depth, open_ = 0, close
    while open_ >= 0:
        depth += {")": 1, "(": -1}.get(toks[open_], 0)
        if depth == 0:
            break
        open_ -= 1
    ret = tuple(toks[: open_ - 1])  # everything before the function's name
    params: "list[tuple[str, ...]]" = []
    cur: "list[str]" = []
    depth = 0
    for t in toks[open_ + 1 : close] + [","]:
        if t == "," and depth == 0:
            # A trailing identifier after a type is the parameter's name.
            if len(cur) > 1 and re.fullmatch(r"\w+", cur[-1]):
                cur = cur[:-1]
            elif "[" in cur and cur.index("[") > 1:
                k = cur.index("[")
                if re.fullmatch(r"\w+", cur[k - 1]):
                    cur = cur[: k - 1] + cur[k:]
            if cur:
                params.append(tuple(cur))
            cur = []
            continue
        depth += {"(": 1, "[": 1, ")": -1, "]": -1}.get(t, 0)
        cur.append(t)
    return (ret, *params)


def _module_fn_names(cfg: dict, module: str) -> "frozenset[str]":
    """The C names of *module*'s functions (`_function`'s ``c_name``)."""
    return frozenset(
        CSYM.stem(cfg, f["name"]) for f in C.module_functions(cfg, module)
    )


def _object_share(
    cfg: dict, comp: str, module: str
) -> "Callable[[str], bool]":
    """Whether a C name is the collocated object *comp*'s own: its symbol
    stem, or a name derived from it (``<stem>_...``), unless it is one of
    *module*'s functions, whose C names share the module's prefix
    (gh-2843)."""
    stem = CSYM.stem(cfg, comp)
    fns = _module_fn_names(cfg, module)

    def owned(name: str) -> bool:
        low = name.lower()
        return (low == stem or low.startswith(stem + "_")) and name not in fns

    return owned


def _carry(
    path: Path,
    old: str,
    owned: "Callable[[str], bool]",
    fns: "frozenset[str]" = frozenset(),
    *,
    header: bool,
) -> None:
    """Carry into the fresh render at *path* every item of *old* -- the
    file it replaced -- that the render does not itself declare.

    gh-2843. The collocated object's core is its module's ``<cname>_core``,
    which also holds what ``jm function`` put there and what the author
    wrote. A render of the object's core replaces the object's own share
    (every item naming something the render declares: its struct, its
    prototypes, its definitions -- the render wins), and everything else of
    *old* is carried, whole, with the comment above it: each ``#include``
    after the render's own, each macro and ``;`` item that is not a
    prototype (a typedef, a global) after those, and each prototype and
    definition at the end (a header's before its C++ close). A
    conditional directive cannot move without what it guards, so a file
    holding one is refused, naming it; `_undo` puts the tree back.

    An item of *old* naming the object's own share (*owned*,
    :func:`_object_share`) that the render no longer declares is the
    previous object's -- an accessor for a state field since removed -- and
    goes with it, as it did when the whole core was rebuilt.

    A module function's definition and declaration (*fns*, its C names)
    are the author's whatever the render holds: the render of a
    ``--functions-in-core`` or ``--inline`` function is a stub, the
    render's prototype has no documentation, and ``--discard`` discards the
    object's bodies, not the module's. Its old item -- with the comment
    above it, the Doxygen the ``.pyi`` docstring is read from -- replaces
    the render's.

    *header* is the ``_core.h`` (closed by its C++ wrapper and guard) as
    opposed to the ``_core.c`` (closed by nothing).
    """
    text = path.read_text(encoding="utf-8")
    old_items = _top_level_items(old)
    old_fn_items = {
        (it.kind, n): it.text
        for it in old_items
        if it.kind in ("def", "decl")
        for n in it.names & fns
    }
    for it in _top_level_items(text):
        for n in it.names & fns:
            if (it.kind, n) in old_fn_items:
                text = text.replace(it.text, old_fn_items[(it.kind, n)], 1)
    ours = frozenset(CSYM.declared(text))
    keep = [
        it
        for it in old_items
        if it.kind != "frame"
        and not (it.names & ours)
        and not any(owned(n) for n in it.names)
        and not (it.kind == "include" and it.text in text)
    ]
    cond = [it.text for it in keep if it.kind == "cond"]
    if cond:
        raise _report.Refusal(
            f"{path} holds a conditional block jm cannot carry into the"
            f" collocated object's render: {'; '.join(cond)}. That core is"
            " the module's as well as the object's, so the block is module"
            " code, which --discard does not drop: --discard discards only"
            " the object's own bodies. Move the block, with what it guards,"
            " to a file of your own -- a header you include, or a .c your"
            " CMakeLists compiles -- then run this again (gh-2843)."
        )
    includes = [it.text for it in keep if it.kind == "include"]
    front = [
        it.text
        for it in keep
        if it.kind == "macro"
        or (it.kind == "decl" and not re.search(r"\)\s*;\s*$", it.text))
    ]
    back = [
        it.text
        for it in keep
        if it.kind == "def"
        or (it.kind == "decl" and re.search(r"\)\s*;\s*$", it.text))
    ]
    if includes or front:
        lines = text.splitlines(keepends=True)
        at = 0
        for n, ln in enumerate(lines):
            if ln.startswith("#include"):
                at = n + 1
        add = "".join(f"{t}\n" for t in includes)
        add += "".join(f"\n{t}\n" for t in front)
        text = "".join(lines[:at]) + add + "".join(lines[at:])
    if back:
        block = "\n\n".join(back) + "\n\n"
        if header:
            close = "#ifdef __cplusplus\n}\n#endif"
            at = text.rindex(close) if close in text else text.rindex("#endif")
            text = text[:at] + block + text[at:]
        else:
            text = text.rstrip() + "\n\n" + block.rstrip() + "\n"
    _textio.write_text(path, text)


def lost_conditionals(old: str, new: str) -> "list[str]":
    """The conditional directives of *old* (``#if``, ``#ifdef`` ...) that
    *new* -- its rebuild -- no longer holds (gh-2843).

    A conditional block cannot be lifted like a function body: what it
    guards moves with it or not at all. `jm regenerate` restores the
    hand-written bodies it can name and nothing else, so a block guarding
    definitions (``#ifdef __SSE2__ ... #endif``) was dropped with no word.
    """
    have = {it.text for it in _top_level_items(new) if it.kind == "cond"}
    return [
        it.text
        for it in _top_level_items(old)
        if it.kind == "cond" and it.text not in have
    ]


class _Placed(NamedTuple):
    """An item of :func:`_top_level_items` with its key and its span."""

    key: "tuple | None"
    item: _Item
    start: int
    end: int


def _placed(text: str) -> "list[_Placed]":
    """*text*'s file-scope items (:func:`_top_level_items`), each with the
    key :func:`merge_core` matches it by across three files, and where it
    lies in *text*.

    The key is the item's kind and the names it declares -- the same
    function's definition, the same prototype, the same macro -- or, for
    an item that declares nothing (an ``#include``, a global without a
    name ``declared`` reads), its code with comments and layout dropped.
    A second item with the same key is told apart by its count. A frame
    line (the include guard, the C++ wrapper) has none: it is never
    jm's to change here.
    """
    from ._docsync import _code_mask

    out: "list[_Placed]" = []
    seen: "dict[tuple, int]" = {}
    pos = 0
    for it in _top_level_items(text):
        at = text.find(it.text, pos)
        pos = at + len(it.text)
        if it.kind == "frame":
            out.append(_Placed(None, it, at, pos))
            continue
        base = (
            (it.kind, it.names)
            if it.names
            else (it.kind, " ".join(_code_mask(it.text).split()))
        )
        seen[base] = seen.get(base, -1) + 1
        out.append(_Placed((base, seen[base]), it, at, pos))
    return out


def _label(it: _Item) -> str:
    """How a refusal names an item: what it declares, or its first line."""
    if it.names:
        return ", ".join(sorted(it.names))
    return _split_lead(it.text)[1].splitlines()[0]


def _split_lead(text: str) -> "tuple[str, str]":
    """An item's text as the comment above it and the code it is.

    >>> _split_lead("/** doc */\\nint f(void);")
    ('/** doc */\\n', 'int f(void);')
    """
    from ._docsync import _code_mask

    mask = _code_mask(text)
    at = len(mask) - len(mask.lstrip())
    return text[:at], text[at:]


def _same(a: str, b: str) -> bool:
    """Whether two texts are one, whatever their line endings."""
    return a.replace("\r\n", "\n") == b.replace("\r\n", "\n")


def stale_items(author: str, old: str) -> "list[str]":
    """The items jm's render of the manifest holds that *author* -- the
    file on disk -- does not: the tree is not at its manifest, so a merge
    against that render would read the difference as the author's
    (gh-3026).

    >>> stale_items("int f(void);\\n", "int f(void);\\nint g(void);\\n")
    ['g']
    >>> stale_items("int f(void);\\nint g(void);\\n", "int f(void);\\n")
    []
    """
    have = {p.key for p in _placed(author)}
    return [
        _label(p.item) for p in _placed(old) if p.key and p.key not in have
    ]


class CoreMerge(NamedTuple):
    """What :func:`merge_core` made of one file."""

    text: str
    #: Each item both the author and the change rewrote, as a sentence.
    conflicts: "list[str]"


def merge_core(author: str, old: str, new: str) -> CoreMerge:
    r"""Merge a manifest change into a core file the author owns (gh-3026).

    *author* is the file on disk, *old* jm's render of it for the manifest
    before the change, and *new* jm's render after it. The result is
    *author*, byte for byte, but where an item -- one of
    :func:`_top_level_items` -- is jm's: an item equal to its *old* render
    takes its *new* render, or goes when *new* has none (the accessor of a
    removed field). An item that differs from *old* is the author's and
    stays where it is, unless *new* rewrites it too: that is a conflict,
    named in the result, and the caller refuses. The comment above an item
    and its code are merged apart, so a note the author put above a
    function jm rewrites stays above the rewritten function.

    What *new* adds goes after the item that precedes it in *new*. The text
    between items -- blank lines, a comment above a preprocessor line -- is
    the author's, but for the file's head and tail, which follow *new*
    where the author left jm's. A CRLF file gets jm's text in CRLF.

    Before this, `jm add` and `jm remove state` deleted the core and kept
    nothing of the author's (``discard=True``); without ``discard`` the
    rebuild kept only function bodies, by name -- and an edited
    ``create()`` whose signature the change moved went silently (gh-267's
    skip), while an unedited ``reset()`` kept its old body and stopped
    covering the new field.

    >>> old = "void r(int *s)\n{\n    s[0] = 0;\n}\n"
    >>> new = "void r(int *s)\n{\n    s[0] = 0;\n    s[1] = 0;\n}\n"
    >>> mine = "#include <math.h>\n\n/* mine */\n" + old
    >>> print(merge_core(mine, old, new).text, end="")
    #include <math.h>
    <BLANKLINE>
    /* mine */
    void r(int *s)
    {
        s[0] = 0;
        s[1] = 0;
    }
    >>> edited = old.replace("= 0;", "= 7;")
    >>> merge_core(edited, old, new).conflicts
    ['r: you changed it, and so does this change']
    """
    crlf = "\r\n" in author
    a_pl, old_pl, new_pl = _placed(author), _placed(old), _placed(new)
    old_at = {p.key: p.item for p in old_pl if p.key}
    new_at = {p.key: p.item for p in new_pl if p.key}
    mine = {p.key: p for p in a_pl if p.key}

    def jm(text: str) -> str:
        text = text.replace("\r\n", "\n")
        return text.replace("\n", "\r\n") if crlf else text

    def three(a: str, o: str, n: str) -> "str | None":
        if _same(a, o):
            return jm(n)
        if _same(o, n) or _same(a, n):
            return a
        return None

    edits: "list[tuple[int, int, str]]" = []
    conflicts: "list[str]" = []
    for p in a_pl:
        if p.key is None:
            continue
        o, n = old_at.get(p.key), new_at.get(p.key)
        if o is None:
            if n is not None and not _same(p.item.text, n.text):
                conflicts.append(
                    f"{_label(p.item)}: you wrote it, and this change"
                    " renders its own"
                )
            continue
        if n is None:
            if _same(p.item.text, o.text):
                # Its whitespace above goes with it.
                edits.append((len(author[: p.start].rstrip()), p.end, ""))
            else:
                conflicts.append(
                    f"{_label(p.item)}: you changed it, and this change"
                    " removes it"
                )
            continue
        (al, ac), (ol, oc), (nl, nc) = (
            _split_lead(t) for t in (p.item.text, o.text, n.text)
        )
        lead, code = three(al, ol, nl), three(ac, oc, nc)
        if lead is None or code is None:
            what = "the comment above it" if code is not None else "it"
            conflicts.append(
                f"{_label(p.item)}: you changed {what}, and so does this"
                " change"
            )
            continue
        if lead + code != p.item.text:
            edits.append((p.start, p.end, lead + code))

    # What `new` adds, after the item before it in `new` that the author's
    # file has -- or, with none, before the first that follows it.
    pending: "list[tuple[int, str]]" = []
    for j, p in enumerate(new_pl):
        if p.key is None or p.key in mine or p.key in old_at:
            continue
        gap = new[new_pl[j - 1].end : p.start] if j else ""
        anchor = next(
            (q.key for q in reversed(new_pl[:j]) if q.key in mine), None
        )
        if anchor is not None:
            pending.append((mine[anchor].end, jm(gap + p.item.text)))
            continue
        after = next((q for q in new_pl[j + 1 :] if q.key in mine), None)
        if after is None:
            pending.append((len(author), jm(gap + p.item.text)))
        else:
            tail = new[p.end : after.start]
            pending.append((mine[after.key].start, jm(p.item.text + tail)))
    edits += [(at, at, text) for at, text in pending]

    # The file's head and tail are jm's where the author left them so.
    if a_pl and old_pl and new_pl:
        for a, o, n in (
            ((0, a_pl[0].start), (0, old_pl[0].start), (0, new_pl[0].start)),
            (
                (a_pl[-1].end, len(author)),
                (old_pl[-1].end, len(old)),
                (new_pl[-1].end, len(new)),
            ),
        ):
            mid = three(
                author[a[0] : a[1]], old[o[0] : o[1]], new[n[0] : n[1]]
            )
            if mid is not None and mid != author[a[0] : a[1]]:
                edits.append((a[0], a[1], mid))

    out, cur = [], 0
    for start, end, text in sorted(edits, key=lambda e: (e[0], e[1])):
        out.append(author[cur:start])
        out.append(text)
        cur = max(cur, end)
    out.append(author[cur:])
    return CoreMerge("".join(out), conflicts)


def carry_module_core(
    cfg: dict,
    comp: str,
    module: str,
    core_h: Path,
    old_h: "str | None",
    core_c: Path,
    old_c: "str | None",
) -> bool:
    """Carry what a collocated object's core held, beside the object's own
    code, into the fresh render of it at *core_h* / *core_c* (gh-2843).

    The rebuild of `jm regenerate` (and `jm add --force`, `jm remove
    state`) for the object whose core is its module's: the render replaces
    the object's share, and every other item -- a module function's
    declaration, the author's helper -- is carried (:func:`_carry`).

    Returns True when either file changed: what `apply` derived from the
    render (the ``.pyi`` and the runtime ``__doc__`` read the header's
    Doxygen) is then stale, and the caller derives it again.
    """
    owned = _object_share(cfg, comp, module)
    fns = _module_fn_names(cfg, module)
    changed = False
    for path, old, header in ((core_h, old_h, True), (core_c, old_c, False)):
        if old is not None and path.exists():
            before = path.read_text(encoding="utf-8")
            _carry(path, old, owned, fns, header=header)
            changed |= path.read_text(encoding="utf-8") != before
    return changed


def _keep_module_core_c(
    path: Path, rendered: str, owned: "Callable[[str], bool]"
) -> None:
    """Give a module's existing ``_core.c`` what its collocated object's
    render defines, without re-rendering it.

    gh-2843 item 1. ``jm object m --module m`` wrote the object's
    ``m_core.c`` over the module's, and the author's own functions in it
    were gone with no prompt. ``_core.c`` is the author's: jm only ever
    ADDS to it a definition it lacks -- the rule `apply` keeps for the same
    file (gh-1294). So each definition the render has and the file lacks
    is appended, with any ``#include`` the render has and the file lacks,
    and nothing the file holds is touched.

    A definition the file already has -- the object's own, kept by `jm
    remove object` and now re-added -- is kept when its signature is the
    render's. With another signature, or for one of the object's own names
    (*owned*) the render no longer defines -- an accessor for a state field
    since dropped -- the module would not build, so that is refused, naming
    it: the old definition is the author's to delete (or to update) first.
    """
    existing = path.read_text(encoding="utf-8")
    have = _top_level_definitions(existing)
    want = _top_level_definitions(rendered)
    stale = [
        n
        for n in have
        if (n in want and _signature(have[n]) != _signature(want[n]))
        or (n not in want and owned(n))
    ]
    if stale:
        raise _report.Refusal(
            f"{path} already defines {', '.join(stale)}, which the object's"
            " header no longer declares (or declares with another"
            " signature) -- the previous object's code. Delete (or update)"
            " those definitions, then run this again (gh-2843)."
        )
    add = [body for name, body in want.items() if name not in have]
    includes = [
        ln
        for ln in rendered.splitlines()
        if ln.startswith("#include") and ln not in existing
    ]
    text = existing
    if includes:
        head = "".join(f"{ln}\n" for ln in includes)
        lines = text.splitlines(keepends=True)
        at = 0
        for n, ln in enumerate(lines):
            if ln.startswith("#include"):
                at = n + 1
        text = "".join(lines[:at]) + head + "".join(lines[at:])
    if add:
        text = text.rstrip() + "\n\n" + "\n\n".join(add) + "\n"
    if text != existing:
        _textio.write_text(path, text)
        print(f"  update  {path}")


def run(
    root: Path,
    object_name: str,
    module: str | None,
    state_vars: list[tuple[str, str, str]] | None = None,
    perf: bool | None = None,
    arg_type: str = "float _Complex",
    return_type: str | None = None,
    array_args: list[tuple[str, str]] = (),
    no_state: bool = False,
    no_step: bool = False,
    no_reset: bool = False,
    process_global: bool = False,
    no_python_bench: bool = False,
    fragment: str = "",
    mutable: bool = False,
    step_delegates: bool = False,
    serializable: bool = False,
    streamable: bool = False,
    async_stream: bool = False,
    stream_block_default: int | None = None,
    impl_body: str | None = None,
    create_impl_body: str | None = None,
    reset_impl_body: str | None = None,
    destroy_impl_body: str | None = None,
    init_params: list[tuple] = (),
    init_post_parse_impl: str = "",
    opaque_fields: list[tuple[str, str]] = (),
    opaque_state: bool = False,
    header_only: bool = False,
    core_family: "C.CoreFamily | None" = None,
    no_ctor_names: "frozenset[str]" = frozenset(),
    controllable_names: "frozenset[str]" = frozenset(),
    state_str_hints: "dict[str, str] | None" = None,
    # gh-2401: each state field's manifest `doc`; manifest-only, so only
    # `jm apply`'s replay passes it, for the manifest it composes.
    state_docs: "dict[str, str] | None" = None,
    variable_output: bool = False,
    multi_output: list[str] = (),
    method_name: str = "run",
    class_name: str | None = None,
    depends_on: list[str] = (),
    extra_link_libs: list[str] = (),
    extra_include_dirs: list[str] = (),
    max_out: int = 0,
    create_fn: str | None = None,
    # gh-2552: the constructor's trailing `const char **why`. Manifest-only,
    # so only `jm apply`'s replay passes it, for the scaffold's render; the
    # key itself is written by `_error.run`, beside the create_error it
    # needs.
    create_why: bool = False,
    destroy: "dict | None" = None,
    # gh-1172: the authored class docstring. Manifest-only -- there is no
    # `jm object --doc` -- so the ONLY caller that passes it is `jm apply`'s
    # replay, which is exactly why it has to exist. See `_apply._object_kwargs`.
    doc: str = "",
    _hint: bool = True,
    # gh-860: KEYWORD-ONLY. It was appended-with-a-default because slotting
    # it ahead of `state_vars` rebinds every positional caller (48 tests
    # said so) — but that let a test-ergonomics constraint decide a
    # correctness question, and the module-object replay then forgot it.
    # `*` removes the positional hazard outright, so position stops being
    # the reason it sits last. It stays DEFAULTED rather than required only
    # because 319 tests legitimately create fresh objects that have no
    # methods; the 4 src call sites all pass it explicitly.
    #
    # Carries the SOURCE manifest's methods during an apply replay, because
    # the temp tree has not replayed them yet.
    *,
    declared_methods: "list[dict] | None" = None,
    # gh-1997: the object's `[[<obj>.extra_methods]]` rows -- manifest-only,
    # so only `jm apply`'s replay passes them, as it passes `destroy`.
    extra_methods: "list[dict] | None" = None,
    # gh-1882, gh-2959: the manifest's `reset_impl` / `create_impl` keys as
    # written -- see `_init.run`, which takes it too.
    impl_decl: "dict[str, str] | None" = None,
    # gh-2215: `jm object --before <obj>` -- place this object ahead of a
    # member in the module's `objects` list (its gh-1985 load order)
    # instead of appending it. Refused before anything is written.
    before: str = "",
    # gh-2470: `jm object --set-state-status-error` rows -- which exception
    # each status `<obj>_set_state` returns raises.
    set_state_status_errors: "list[dict] | None" = None,
) -> None:
    if set_state_status_errors:
        # gh-2470: asked BEFORE anything renders, by the check `load` makes
        # of a hand-written manifest. `load` runs only after `_init.run` has
        # rendered the binding, and a row the renderer cannot emit (a
        # `{slot}` set_state has no scope for) crashed it with a raw
        # ValueError instead of this refusal.
        _ss_why = C._set_state_status_errors_errors(
            {
                object_name: {
                    "serializable": "true" if serializable else "",
                    C.SET_STATE_STATUS_ERRORS: set_state_status_errors,
                }
            }
        )
        if _ss_why:
            raise _report.Refusal(_ss_why[0])
    # gh-2112: a state field or init param named twice, refused before
    # anything renders, by the check `load` and `save` make of a manifest.
    # The rows alone, not a one-object manifest: the object's name may be a
    # reserved key (`jm object module`), refused below as such.
    _dupes = C.duplicate_row_errors(
        f"'{object_name}' state", [{"name": v[0]} for v in state_vars or []]
    ) + C.duplicate_row_errors(
        f"'{object_name}' init_params",
        [{"name": p[0]} for p in init_params or []],
    )
    if _dupes:
        raise _report.Refusal.of(_dupes)
    if before and (
        why := C.before_why_not(
            C.load(root) if (root / C.FILENAME).exists() else {},
            module,
            before,
        )
    ):
        raise _report.Refusal(why)
    # gh-588: `opaque_state` forward-declares the struct, so anything that
    # dereferences it from the PUBLIC header is incoherent. Say so here rather
    # than let the user meet it as an incomplete-type error in generated C they
    # did not write.
    if opaque_state and not no_step:
        print(
            "error: --opaque-state requires --no-step.\n"
            f"The generated {CSYM.stem(root, object_name)}_step() is "
            "`static inline` in the "
            "public header and\ndereferences the state, which an opaque type "
            "cannot satisfy. Use --no-step,\nor drop --opaque-state.",
            file=sys.stderr,
        )
        sys.exit(1)
    if opaque_state and state_vars:
        print(
            "error: --opaque-state cannot be combined with --state.\n"
            "A declared state variable generates a field in the struct jm "
            "publishes, and\n--opaque-state exists to stop publishing it. "
            "Hand-write the fields in\n"
            f"{object_name}_core.c and expose what callers need as "
            "properties.",
            file=sys.stderr,
        )
        sys.exit(1)
    C.require_name(object_name, "object")
    # The element type of the `--variable-output` method this command adds:
    # the return type, else the ARG type. It is an output ELEMENT, where
    # `T[]` stays `T[]`, so the step() default `resolve_return_type`
    # applies is the wrong rule for it.
    vo_return_type = return_type or arg_type
    # gh-1885: `_method.run` refuses a variable-output method with no
    # output element, but this command writes the whole object before it
    # gets there. Asked up front, by the same predicate, so a refusal
    # leaves no object behind either.
    if variable_output:
        from . import _outbuf

        _element_why = _outbuf.element_why_not(
            f"method '{object_name}.{method_name}'",
            variable_output=True,
            record_dtype="",
            borrow=None,
            out_type="",
            return_type=vo_return_type,
            remedy=(
                "`jm object --variable-output` takes it from --return-type, "
                "else --arg-type:\n"
                "  pass --return-type <T> (after any --preset), or drop "
                "--variable-output and\n"
                f"  add the method with `jm method {object_name} "
                f"{method_name} --variable-output\n"
                "  --return-type <T>`."
            ),
        )
        if _element_why:
            raise _report.Refusal(_element_why)

    cfg_path = root / C.FILENAME
    if not cfg_path.exists():
        print(
            f"error: no {C.FILENAME} found in {root}.\nRun 'just-makeit new' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    cfg = C.load(root)
    # gh-2142: an object named for a module's cname writes into that
    # module's directory -- refused, before anything is written, by the one
    # rule `load` and `save` ask, of the manifest as it would read with this
    # object in it: this verb writes files before it saves. An unknown
    # --module is left to its own error below.
    if module is None or module in C.modules(cfg):
        clashes = C.namespace_errors(
            {
                **C.with_module_member(cfg, module, object_name),
                object_name: {},
            }
        )
        if clashes:
            raise _report.Refusal.of(clashes)
        # gh-2926: and a class or symbol stem in CPython's namespace.
        CSYM.refuse_reserved(
            {
                **C.with_module_member(cfg, module, object_name),
                object_name: {"class_name": class_name},
            }
        )

    # No --module -> standalone object (own .so)
    if module is None:
        from . import _init

        _init.run(
            root,
            object_name,
            state_vars,
            declared_methods=declared_methods,
            perf=perf,
            arg_type=arg_type,
            return_type=return_type,
            array_args=array_args,
            no_state=no_state,
            no_step=no_step,
            header_only=header_only,
            core_family=core_family,
            no_reset=no_reset,
            process_global=process_global,
            no_python_bench=no_python_bench,
            fragment=fragment,
            mutable=mutable,
            step_delegates=step_delegates,
            serializable=serializable,
            set_state_status_errors=set_state_status_errors,
            streamable=streamable,
            async_stream=async_stream,
            stream_block_default=stream_block_default,
            impl_body=impl_body,
            create_impl_body=create_impl_body,
            reset_impl_body=reset_impl_body,
            destroy_impl_body=destroy_impl_body,
            init_params=init_params,
            init_post_parse_impl=init_post_parse_impl,  # gh-2401
            opaque_fields=opaque_fields,
            opaque_state=opaque_state,
            no_ctor_names=no_ctor_names,
            controllable_names=controllable_names,
            state_str_hints=state_str_hints,
            state_docs=state_docs,
            class_name=class_name,
            depends_on=list(depends_on),
            extra_link_libs=list(extra_link_libs),
            extra_include_dirs=list(extra_include_dirs),
            create_fn=create_fn,
            create_why=create_why,
            destroy=destroy,
            doc=doc,
            _hint=_hint and not variable_output,
            extra_methods=extra_methods,  # gh-1997
            impl_decl=impl_decl,  # gh-1882, gh-2959
        )
        if variable_output:
            from . import _method as _M

            _M.run(
                root,
                object_name,
                method_name,
                module=None,
                arg_type="void",
                return_type=vo_return_type,
                variable_output=True,
                multi_output=list(multi_output),
                max_out=max_out,
            )
        return

    # --module given -> in-module path
    mods = C.modules(cfg)
    if module not in mods:
        print(
            f"error: module '{module}' not found. "
            f"Run 'just-makeit module {module}' first.",
            file=sys.stderr,
        )
        sys.exit(1)
    # gh-2116: an object is a member of its module: it is registered in the
    # module's CMakeLists, aggregator, `__init__.py` and `.pyi`, which a
    # `no_generate` module keeps by hand.
    from . import _regenerate

    _regenerate.refuse_hand_written_member(
        cfg, module, f"add object '{object_name}' to module '{module}'"
    )

    if object_name in C.module_objects(cfg, module):
        print(
            f"error: object '{object_name}' already exists in module '{module}'.",
            file=sys.stderr,
        )
        sys.exit(1)
    if object_name in C.components(cfg):
        print(
            f"error: '{object_name}' already exists as a standalone component.",
            file=sys.stderr,
        )
        sys.exit(1)

    pkg = C.project_name(cfg)
    version = C.project_version(cfg)
    if perf is None:
        perf = C.is_perf(cfg)
    # gh-1489: render from the resolved types, persist the declared ones --
    # see `C.resolve_init_param_tuples`.
    declared_init_params = list(init_params)
    init_params = C.resolve_init_param_tuples(cfg, init_params)

    # state_vars is None only when the CLI got no --state (use the starter
    # `gain` so a fresh `jm object` isn't empty); an explicit [] (e.g. apply
    # replaying an object whose last field was removed) stays empty.
    if no_state:
        vars_ = []
    elif state_vars is None:
        # gh-2215: no starter in an opaque-managed struct, as `_init.run`.
        _has_opaque = bool(opaque_fields) or opaque_state
        vars_ = [] if _has_opaque else [("gain", "double", "0.0")]
    else:
        vars_ = list(state_vars)
    # gh-2427: the manifest as it will read once this object joins its
    # module. In the nested layout an object's header, and every native file
    # mirroring it, sit under the module's path (`_incpath.core_dir`), and
    # the manifest records the membership only after the files below are
    # written -- so where they go is asked of this owner, not of the disk.
    layout_owner = C.with_module_member(cfg, module, object_name)
    ctx = _make_object_ctx(
        object_name,
        module,
        pkg,
        version,
        vars_,
        arg_type,
        return_type,
        perf=perf,
        array_args=array_args,
        no_state=no_state,
        no_step=no_step,
        no_reset=no_reset,
        mutable=mutable,
        step_delegates=step_delegates,
        init_params=init_params,
        init_post_parse_impl=init_post_parse_impl,
        class_name=class_name,
        opaque_fields=opaque_fields,
        no_ctor_names=no_ctor_names,
        controllable=[
            (n, ct) for n, ct, _ in vars_ if n in controllable_names
        ],
        block_sizes=C.project_bench_block_sizes(cfg),
        create_fn=create_fn,
        create_why=create_why,  # gh-2552
        owner=layout_owner,
        # gh-1761: no `str_hints` here. This ctx renders the module object's
        # create-only files, never its binding fragment: that is
        # `_regenerate_module`'s, which reads the hint back from the
        # manifest `add_component` below writes it into.
        # gh-1882: this ctx DOES render the reset tests, from the argument.
        reset_impl=reset_impl_body is not None,
        # gh-2959: and the accessor tests, as the manifest will say.
        create_impl=bool(
            Ctx.declared_create_impl(
                {object_name: impl_decl or {}}, object_name
            )
        ),
    )
    ctx.update(
        Ctx.make_methods_ctx(
            ctx["component"],
            ctx["Component"],
            [],
            pkg=pkg,
            module_dir=ctx["module_dir"],
            py_create_args=ctx.get("py_create_args", ""),
            no_state=no_state,
            serializable=serializable,
            csym=ctx["csym"],
            set_state_status_errors=set_state_status_errors,
        )
    )
    # gh-1509: the C triplet the binding calls, declared in the sacred
    # header and defined in `_core.c` -- a working one when every field's
    # bytes are its value, a refusing stub otherwise.
    ctx.update(
        Ctx.make_serializable_core_ctx(
            ctx["component"],
            serializable,
            Ctx.state_blob_fields(vars_, opaque_fields, array_args),
            csym=ctx["csym"],
        )
    )
    # gh-481: a fresh object declares no warnings, but the slot must resolve
    # or this path's _ext.c ships with a literal <<init_warn_block>> in it.
    ctx.update(Ctx.make_warnings_ctx(ctx["component"], ctx["Component"], []))
    # gh-482: undeclared at creation -> the historical MemoryError block.
    # gh-509: name the override constructor in the NULL message when set.
    ctx.update(
        Ctx.make_errors_ctx(
            ctx["component"], create_fn=create_fn, csym=ctx["csym"]
        )
    )
    # gh-541/gh-544: same as the standalone path in _init.run — this render
    # stamps the sacred _core.h/_core.c destroy signature as well as the glue.
    _methods_now = (
        declared_methods
        if declared_methods is not None
        else C.methods(cfg, ctx["component"])
    )
    ctx.update(
        # A freshly created object has no extra methods yet, so [] is the
        # truth here rather than "unknown" — and it makes a destroy spec that
        # names an `exit` at creation time fail with the useful message
        # ("not a declared method") instead of the plumbing one.
        Ctx.make_destroy_ctx(
            ctx["component"],
            ctx["ComponentW"],
            destroy,
            # gh-856: was a hardcoded []. `jm apply` REPLAYS creation for
            # existing objects, so [] was not "no methods yet" but the
            # opposite of the truth.
            _methods_now,
            class_name=class_name or "",
            # gh-1326: `jm apply` replays creation through here, and this was
            # the site that dropped `create_fn` -- the derivation was correct
            # in isolation and never reached the render.
            create_fn=create_fn or "",
            csym=ctx["csym"],
            # gh-2187: from the state THIS render holds (`vars_`), not the
            # manifest, which a fresh `jm object --state` has not written yet.
            lends=_borrow.lends_from(
                _methods_now, C.properties(cfg, ctx["component"]), vars_
            ),
            properties=C.properties(cfg, ctx["component"]),
        )
    )

    if create_impl_body is not None:
        ctx["create_assignments"] = _indent_body(create_impl_body)
    # gh-542: with no_reset there is no <comp>_reset() to hold a body, so a
    # lifted reset impl would be spliced into the file bare. Drop it.
    if reset_impl_body is not None and not no_reset:
        ctx["reset_assignments"] = _indent_body(reset_impl_body)
    if destroy_impl_body is not None:
        ctx["destroy_impl"] = _indent_body(destroy_impl_body) + "\n"

    # The object's OWN test/bench executables must link both its explicit
    # extra_link_libs AND its depends_on cores — the core calls the
    # dependency's functions (e.g. a sibling's create() via create_impl), so
    # without the dep OBJECT lib the test/bench fail to link (gh-174 follow-up).
    # A depends_on entry may be a component (`nco` -> nco_core) or a bare link
    # target (`lo_core`); normalise to a single `<name>_core` (gh-130). gh-280:
    # flatten the closure so an object need only declare its direct deps — jm
    # adds the transitive cores the test/bench link line otherwise lacks.
    _dep_cores = C.transitive_dep_cores(cfg, depends_on)
    # gh-2955: *extra_link_libs* is the raw list. The test and benchmark
    # link every entry; what ships leaves the `test_only` rows out.
    _shipped_libs = C.dep_names(C.shipped_deps(extra_link_libs))
    _obj_libs = C.every_link_name(extra_link_libs) + _dep_cores
    # gh-132: expose extra_link_libs_block so CMakeLists_object_core.cmake
    # can include the deps in test/bench target_link_libraries.
    ctx["extra_link_libs_block"] = (
        "\n    ".join(_obj_libs) + "\n    " if _obj_libs else ""
    )
    # gh-160: also link the OBJECT lib itself (PUBLIC) so the deps propagate
    # transitively to every consumer — the aggregating Python extension as well
    # as test/bench. Mirrors extra_link_on_core (_init.py) for standalone
    # components. Without this, a cross-module dep like ["obj_a_core"] reaches
    # only test/bench and the Python .so fails with undefined symbols.
    # gh-537: test-only deps stay off the core's PUBLIC link line — from there
    # they would propagate into the Python extension and ship after all, which
    # is exactly what test_only exists to prevent. They remain on
    # extra_link_libs_block (test/bench) above.
    _test_only = C.test_only_dep_cores(cfg, depends_on)
    _core_pub_libs = [
        lib for lib in _shipped_libs + _dep_cores if lib not in _test_only
    ]
    ctx["extra_link_on_object_core"] = R.core_link_c(
        ctx["component"],
        _core_pub_libs,
        # gh-1432: the in-scope flag, NOT `C.is_header_only(cfg, ...)`.
        # At object-creation the component is not in the manifest yet, so
        # the lookup answers False and the line reverts to `PUBLIC` --
        # the same trap `_param_headers_at_create` exists for. The sibling
        # `object_core_decl` below reads this very variable, and the two
        # must agree or the library is INTERFACE and its link line is not.
        header_only,
        include=False,
    ) + W.combined_link_c(
        _shipped_libs,
        header_only,
        frozenset(W.declared_cores(_DOC_ROOT_OVERRIDE or root)),
    )
    # gh-531: same for include dirs. The module's own extra_include_dirs count
    # too — a collocated object belongs to the module, and if the module needs a
    # vendored header its objects' cores generally do as well. Without this the
    # only fix was reshaping the project (doppler moved a private header into
    # native/inc/ to work around it).
    _all_incs = _core_include_dirs(
        extra_include_dirs,
        C.extra_include_dirs(cfg, module) if module else [],
    )
    ctx["extra_include_dirs_on_object_core"] = R.core_link_c(
        ctx["component"],
        _all_incs,
        header_only,
        include=True,
    )

    # gh-1311: the core library's KIND. A header-only component has no
    # `_core.c`, and an OBJECT library with no sources fails configure.
    ctx["object_core_decl"] = R.object_core_decl(ctx["component"], header_only)

    # gh-1311: the SECOND header render. `_init.run` has its own, and wiring
    # only that one left this path writing `<<create_decl>>` /
    # `<<destroy_decl>>` / `<<inline_core>>` verbatim -- caught loudly by
    # gh-1199's refusal to write a file still carrying unfilled slots, which
    # is exactly the "you wired one path" mistake that gate exists for.
    Ctx.apply_header_only(ctx, header_only, core_family)

    # gh-170: include each depends_on component's header so opaque fields of
    # its types compile (mirrors the standalone path in _init.run). Only deps
    # with a real header are included — a bare link target like `lo_core` is
    # skipped. gh-432: method params' `header` keys (a capsule param's
    # foreign type) are included the same way when the header exists.
    from ._init import _core_h_includes, _param_headers_at_create

    ctx["depends_includes"] = "".join(
        "\n" + line
        for _inc, line in _core_h_includes(
            root,
            depends_on,
            # gh-1893: the init-params' headers too, read off the argument --
            # the object is not in the manifest yet, which is the gh-790 trap
            # the standalone path in `_init.run` already reads around.
            _param_headers_at_create(cfg, object_name, init_params),
        )
    )

    def r(tmpl):
        return R.render(tmpl, ctx)

    comp = ctx["component"]
    print(
        f"just-makeit: adding object '{comp}' to module '{module}' in project '{pkg}'"
    )
    print()

    # Perf headers (the JM_DEFINE_STEPS macro + SIMD helpers) live once at the
    # project-root include dir, shared by every component. The standalone path
    # writes them in _init.run; the module path must do the same, else a
    # --perf object added to a non-perf project emits `#include "jm_perf.h"`
    # in its core.h against a file that was never created -> fatal build
    # error. Persist project.perf too so jm apply reproduces the perf build.
    if perf:
        if not C.is_perf(cfg):
            cfg.setdefault("project", {})["perf"] = "true"
        perf_h = INC.path(root, "jm_perf.h")
        if not perf_h.exists():
            _write(perf_h, r(R.JM_PERF_H), "create")
        simd_h = INC.path(root, "jm_simd.h")
        if not simd_h.exists():
            _write(simd_h, R.JM_SIMD_H, "create")

    # C library files (OBJECT lib only — no standalone Python module).
    # Object creation is create-only (the verb errors on a duplicate name),
    # so the sacred files are written fresh — never spliced.
    # gh-2459: only into a directory jm can show is its own -- under nested
    # `native/src/<package>/` overlaps names authors use (third_party, ext).
    # (The object that shares its module's directory finds the module's
    # own files there, written a command ago.)
    if comp != C.collocated_object(layout_owner, module):
        INC.refuse_occupied(root, layout_owner, comp)
    # gh-1983: and its binding fragment, which lives in the module's
    # directory, not its own.
    refuse_stale_fragment(
        root, layout_owner, module, comp, f"object '{comp}'", creating=comp
    )
    core_h_path = INC.core_h(root, comp, layout_owner)
    # gh-2843 item 1: the collocated object's core IS its module's, which
    # may already hold the module's function declarations and the author's
    # own C. The object's render replaces the header, then what the module's
    # header held is carried back (`_carry`); `_core.c` is
    # only appended to (`_keep_module_core_c`), never re-rendered.
    collocated = comp == C.collocated_object(layout_owner, module)
    old_core_h = (
        core_h_path.read_text(encoding="utf-8")
        if collocated and core_h_path.exists()
        else None
    )
    _write(
        core_h_path,
        r(R.COMPONENT_CORE_H),
        "update" if core_h_path.exists() else "create",
    )
    if old_core_h is not None:
        _carry(
            core_h_path,
            old_core_h,
            _object_share(layout_owner, comp, module),
            header=True,
        )
    if impl_body is not None and not no_step:
        from . import _impl as I

        h_text = core_h_path.read_text(encoding="utf-8")
        h_text = I.patch_function_body(
            h_text, f"{CSYM.stem(root, comp)}_step", impl_body
        )
        _textio.write_text(core_h_path, h_text)
    # gh-1321: the peer of the same guard in `_init.run`. A header-only
    # component has nothing out-of-line to scaffold, and writing an empty
    # `_core.c` is worse than not writing one: the CMake core library is
    # INTERFACE and never compiles it, so it looks authoritative and reaches
    # no build. This path wrote it unconditionally, which is how a module
    # object ended up with an INTERFACE library AND a source file.
    if not header_only:
        core_c_path = INC.src_path(root, comp, layout_owner) / f"{comp}_core.c"
        if collocated and core_c_path.exists():
            _keep_module_core_c(
                core_c_path,
                r(R.COMPONENT_CORE_C),
                _object_share(layout_owner, comp, module),
            )
        else:
            _write(
                core_c_path,
                r(R.COMPONENT_CORE_C),
                "update" if core_c_path.exists() else "create",
            )
    # gh-2114: the collocated object's CMakeLists IS the module's own file,
    # which `_regenerate_module` below renders whole -- this object's core
    # included -- after asking `apply`'s questions of it. Writing it here
    # first erased an author's OBJECT library before that ask could see it,
    # so the module's render is that file's one writer.
    if not collocated:
        obj_cmake_path = (
            INC.src_path(root, comp, layout_owner) / "CMakeLists.txt"
        )
        _write(
            obj_cmake_path,
            R.with_extra_cmake(r(R.CMAKE_LISTS_OBJECT_CORE), comp),
        )
        # Propagate any external-library cmake blocks from sibling objects
        # so the new component picks up the same if(SOME_LIB) include/link
        # wiring without manual edits (e.g. if(DOPPLER_C_LIB) in
        # doppler-based projects).
        _copy_external_cmake_blocks(root, comp, obj_cmake_path)
    # gh-806: via the one renderer that stamps the scaffold check count.
    _write(
        INC.native_path(root, "test", comp, layout_owner),
        R.render_component_test_c(ctx),
    )
    # gh-934: the shared assertion harness, written once per project like
    # jm_bench.h beside the benchmarks. Create-only -- `apply` never rewrites
    # it, so a project may extend it.
    jm_test_h = root / INC.harness_rel(INC.TESTS_DIR)
    if not jm_test_h.exists():
        # Rendered: its #include of clib_common.h is spelled by the layout.
        _write(jm_test_h, r(R.JM_TEST_H))

    _write(
        INC.native_path(root, "bench", comp, layout_owner),
        r(R.NO_STEP_BENCH_C if no_step else R.COMPONENT_BENCH_C),
    )
    jm_bench_h = root / INC.harness_rel(INC.BENCH_DIR)
    if not jm_bench_h.exists():
        _write(jm_bench_h, R.JM_BENCH_H)

    # Python tests and benchmarks for this module object — under the nested
    # pypath (src/<pkg>/dsp/filters/) for a dotted module id.
    # gh-523: honour the module's `package` override so the per-object tests
    # and benchmarks land beside the .so, not in a directory named after the
    # module that nothing else uses. gh-2054: from the one answer, which the
    # element contract's directory reads too -- it belongs beside this test.
    _out_pkg = ctx["module_dir"]
    pkg_mod_dir = root / "src" / pkg / _out_pkg
    # The generated test/bench import `from <package>.<module> import <Class>`,
    # which must name the package the .so actually lands in — the `package`
    # override when set, else the module's own pypath as a dotted import path.
    # Without a package override this is exactly the module id (flat or
    # dotted), so unpackaged modules render byte-identically.
    _py_ctx = {
        **ctx,
        "module": class_import_path("", _out_pkg),
        "class_import": R.class_import(
            class_import_path(pkg, _out_pkg), ctx["Component"]
        ),
        # gh-2514: the benchmark's own path, held to 79 columns.
        "bench_run": R.bench_run(
            f"src/{pkg}/{_out_pkg}/{C.PY_BENCH_DIR}/bench_{comp}.py",
            C.is_pytest_benchmark(cfg),
        ),
    }

    def r_py(tmpl):
        return R.render_scaffold_py(tmpl, _py_ctx)

    tests_init = pkg_mod_dir / C.PY_TESTS_DIR / "__init__.py"
    if not tests_init.exists():
        _write(tests_init, R.TESTS_INIT_PY)
    test_py_tmpl = (
        R.MODULE_PYTEST_TEST_PURE if C.is_pytest(cfg) else R.MODULE_PYTEST_TEST
    )
    bench_py_tmpl = (
        R.MODULE_BENCH_PYTEST_BM
        if C.is_pytest_benchmark(cfg)
        else R.MODULE_BENCH_PY
    )
    # gh-1489: born owned, as the standalone test is (`_init`).
    _write(
        pkg_mod_dir / C.PY_TESTS_DIR / f"test_{comp}.py",
        R.owned_scaffold(r_py(test_py_tmpl), f"test_{comp}.py"),
    )
    benchmarks_init = pkg_mod_dir / C.PY_BENCH_DIR / "__init__.py"
    if not benchmarks_init.exists():
        _write(benchmarks_init, "")
    # gh-1528: born owned, as the standalone benchmark is (`_init`).
    # gh-2316: and declined the same way.
    if not no_python_bench:
        _write(
            pkg_mod_dir / C.PY_BENCH_DIR / f"bench_{comp}.py",
            R.owned_scaffold(r_py(bench_py_tmpl), f"bench_{comp}.py"),
        )

    # Update config before regenerating module (so module_objects is up-to-date)
    C.add_to_module(cfg, module, comp, before=before)
    # gh-2459: placed where the nested layout puts it, in an empty
    # directory (checked above): on record, so `apply` knows it is jm's.
    C.record_created(root, cfg, module, comp)
    C.add_component(
        cfg,
        comp,
        vars_,
        arg_type_=arg_type,
        return_type_=return_type,
        array_args_=array_args,
        no_state_=no_state,
        no_step_=no_step,
        no_reset_=no_reset,
        process_global_=process_global,
        fragment_=fragment,
        opaque_state_=opaque_state,
        # gh-1321: the MODULE path's recorder never forwarded this, so a
        # `--header-only` module object recorded no such key -- the CMake took
        # the header-only branch (INTERFACE library) while everything that
        # reads the manifest took the ordinary one. `add_component` enumerates
        # keys one by one, so an unnamed key is silently absent rather than an
        # error, which is the same trap `_apply` and `_script` carry.
        header_only_=header_only,
        core_family_=core_family,
        mutable_=mutable,
        step_delegates_=step_delegates,
        serializable_=serializable,
        set_state_status_errors_=set_state_status_errors,
        streamable_=streamable,
        async_stream_=async_stream,
        stream_block_default_=stream_block_default,
        init_params_=declared_init_params,
        class_name_=class_name,
        create_fn_=create_fn,
        depends_on_=list(depends_on),
        opaque_fields_=list(opaque_fields),
        no_ctor_names_=no_ctor_names,
        controllable_names_=controllable_names,
        state_str_hints_=state_str_hints,
        state_docs_=state_docs,  # gh-2401
        # gh-160: persist extra_link_libs/extra_include_dirs for module objects
        # too (the standalone path already did). Without this they're dropped
        # from the manifest, so the module aggregation can't propagate a
        # cross-module dep to the Python extension and reload/apply lose it.
        extra_link_libs_=list(extra_link_libs),
        extra_include_dirs_=list(extra_include_dirs),
        # gh-1172: BEFORE `_regenerate_module` below, which reads this same
        # in-memory cfg to render the module's `.pyi` and aggregator. Without
        # it the replay's temp manifest has no `doc`, its `.pyi` carries the
        # generic seed, and `_sync_aggregates` copies that seed over the real
        # file -- while `_docsync` (which reads the REAL cfg) had already put
        # the right text in the runtime face beside it.
        doc_=doc,
        init_post_parse_=init_post_parse_impl,  # gh-1971
    )

    # gh-1117: the contract header, on the module-object path too. This
    # is the PEER of the write in `_init.run`; wiring only that one left
    # a module object -- which is where doppler's case lives -- with a
    # published rendezvous and no header telling the author what to
    # implement.
    _pg_h = _procglobal.render_header(cfg, comp, process_global)
    if _pg_h:
        _write(
            INC.path(root, _procglobal.header_name(comp, layout_owner)),
            _pg_h,
        )
    # gh-541/gh-544: persist the destructor contract BEFORE the aggregate
    # re-render below — _regenerate_module reads it back out of this same
    # in-memory cfg to fill the object's COMPONENT_TYPE_SECTION slots.
    C.set_destroy_spec(cfg, comp, destroy or {})
    # gh-1997: the extra-method rows, before the same re-render, which
    # renders their table rows and the aggregator's prototypes from them.
    C.set_extra_methods(cfg, comp, extra_methods or [])
    # gh-1882: and the declared bodies, before the same re-render, whose
    # `.pyi` asks `Ctx.manifest_reset_is_authors` whether to demo reset()
    # and `_stubs.class_state_vars` what it may read back (gh-2959).
    cfg[comp].update(impl_decl or {})

    # Regenerate module ext.c + CMakeLists + subpackage __init__
    _regenerate_module(root, cfg, module, pkg)

    # Save config -- BEFORE the two root writers below (gh-1985), which place
    # *comp* by the order of the manifest on disk, as `apply` does. Until the
    # save that manifest has no *comp*, so the block went to the top and the
    # include to the bottom whatever the order: a standalone object added
    # after a module object was then in the wrong place in both files.
    C.save(root, cfg)
    print(f"  update  {cfg_path}")

    # Root CMakeLists: insert add_subdirectory into Components sentinel section,
    # then wire OBJECT library into both shared and static C library targets.
    # These two operations are independent: a same-name module (module.agc with
    # object "agc") may have the add_subdirectory already present from the
    # `just-makeit module` step, but the target_sources lines still need adding.
    # gh-1321: peer of the same guard in `_init.run`. A header-only core is an
    # INTERFACE library, and `$<TARGET_OBJECTS:>` on one is a CONFIGURE error
    # -- not a tidiness point, the project does not build. This path wired it
    # unconditionally, so `--header-only --module X` produced a tree that
    # cmake refuses outright.
    # gh-2906: the root CMakeLists and the umbrella through the one write
    # guard, as `apply` writes them.
    from ._apply import holding

    with holding(cfg, root, [root / "CMakeLists.txt"]):
        _splice_cmake_component(
            root,
            pkg,
            comp,
            _dep_core_libs(depends_on)
            + ([] if header_only else [f"{comp}_core"]),
            owner=cfg,
        )

    # Umbrella header
    umbrella = INC.path(root, f"{pkg}.h")
    from ._init import insert_umbrella_include

    with holding(cfg, root, [umbrella]) as _h:
        insert_umbrella_include(root, comp)
    if _h.changed:
        print(f"  update  {umbrella}")

    if variable_output:
        from . import _method as _M

        _M.run(
            root,
            object_name,
            method_name,
            module=module,
            arg_type="void",
            return_type=vo_return_type,
            variable_output=True,
            multi_output=list(multi_output),
            max_out=max_out,
        )
    else:
        print()
        print(f"{Color.done('Done!')}  {Color.cmd('cmake --build build')}")
