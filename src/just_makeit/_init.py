"""
_init.py — standalone object scaffolding (internal).

Called by `just-makeit object` (no --module) and `just-makeit new --object`.
"""

from __future__ import annotations

from . import _inflight
from . import _textio
from . import _keys as K

import re
import sys
from pathlib import Path
from typing import Iterable, NamedTuple

from . import _borrow
from . import _config as C
from . import _procglobal
from . import _report
from . import _context as Ctx
from . import _render as R
from ._docstring import class_import_line
from ._builtins import overridden_builtin_slots, require_param_names
from . import _docstring
from . import _incpath as INC
from . import _links as LK
from . import _msvc
from . import _csym as CSYM
from ._docstring import scaffold_doc_block

# gh-981/gh-984: the combined-C-library wiring — emitter and detector — lives
# in one module so a reader cannot look for a line the writer does not write.
# Re-exported here because every generator already imports from `_init`.
from ._libwiring import (  # noqa: F401
    COMPONENTS_SENTINEL,
    MODULES_SENTINEL,
    cmake_core_wiring,
    combined_link_c,
    component_core_libs,
    declared_cores,
    dep_core_libs,
    order_sections,
    splice_cmake_component,
)


def append_component_body(
    root: Path, component: str, stub: str, *, header_only: bool
) -> Path:
    """Write a new C body for *component* and return the file it went into.

    gh-1321. One home for *where does a body go*, because the answer stopped
    being "``_core.c``" when gh-1311 landed and every writer had its own copy
    of the old answer. `jm method` opened that path unconditionally and
    crashed with ``FileNotFoundError`` on a header-only component -- the file
    the feature deliberately does not create.

    For a header-only component the body is emitted ``static inline`` into the
    **header**, exactly as gh-1311 relocates ``create``/``destroy``/``reset``/
    ``steps`` -- the same :func:`_context._state.staticize`, not a second one.
    It is inserted before the ``extern "C"`` close, which is where the
    ``inline_core`` slot puts the bodies written at creation time, so
    everything a header-only component defines ends up in one place and in the
    same form.

    **No prototype may accompany it.** A non-static declaration ahead of a
    ``static inline`` definition is ``static declaration of 'f' follows
    non-static declaration``, so the definition in the header has to BE the
    declaration. Measured: nothing emits one today —
    ``_inject_decls_into_core_h`` skips a symbol the header already defines,
    and the standalone path re-renders the header from the manifest. That is a
    property of those two, not of this function, so it is pinned by a test
    that counts declarations rather than by a guard here that could not be
    made to fail.

    gh-1310: a macro-family member gets **no** body at all. Its definitions
    all come from the family macro, so a stub here would be a second
    definition; the member belongs in the hand-written family header, and
    the gh-1361 link-check test names it until it is written there. This is
    reached from `apply`'s replay of a template's methods and properties,
    which runs these verbs on each instance in the temp tree.
    """
    header = INC.core_h(root, component)
    if C.core_family(C.load(root), component) is not None:
        return header
    if not header_only:
        path = INC.src_path(root, component) / f"{component}_core.c"
        _textio.write_text(
            path, path.read_text(encoding="utf-8") + "\n" + stub
        )
        print(f"  update  {path}")
        return path

    from ._context._state import family_declarations
    from ._context._state import staticize

    path = INC.core_h(root, component)
    text = path.read_text(encoding="utf-8")
    body = staticize(stub if stub.endswith("\n") else stub + "\n")
    marker = "#ifdef __cplusplus"
    # The LAST one closes the extern "C" block; the first opens it.
    cut = text.rfind(marker)
    if cut == -1:  # no C++ guard: fall back to the include guard's #endif
        cut = text.rfind("#endif")
    text = text[:cut] + body + "\n" + text[cut:]
    # gh-1679: the body lands below the inline step, which may call it, so
    # a `static inline` prototype goes above the step too (see above for
    # why it must be static).
    step_at = step_def_start(text, CSYM.stem(path, component))
    if step_at is not None:
        proto = family_declarations(body)
        text = text[:step_at] + proto + "\n" + text[step_at:]
    _textio.write_text(path, text)
    print(f"  update  {path}")
    return path


def _to_title(snake: str) -> str:
    """C-side class name for *snake* — see ``_config.default_class_name``.

    Kept as a local alias because the C generators call it in a dozen places;
    the derivation itself lives in one module (gh-628), shared with the stub
    generator that used to disagree with it.
    """
    return C.default_class_name(snake)


def standalone_extra_include(
    root: Path, component: str, extra_methods: "list[dict]" = ()
) -> str:
    """``#include`` for a standalone object's hand-written extra (gh-543).

    Mirrors what the module aggregator has always done for
    ``<module>_ext_<obj>_extra.c`` (``_render.render_module_ext_aggregator``).
    jm never creates or modifies the file; it only wires it in when it exists,
    so hand-written code survives every regeneration of the glue around it.

    gh-1997: or when *extra_methods* -- the object's
    ``[[<obj>.extra_methods]]`` rows -- declares a function the file must
    define, whether or not it is written yet (gh-1516's rule for a
    composer): the build fails without it either way, and ``No such file``
    names the fix, where an undefined function named only the symbol.

    Returns ``""`` when there is no such file and no row, which is the
    overwhelmingly common case and renders byte-identically to before this
    slot existed.
    """
    extra = f"{component}_ext_extra.c"
    if extra_methods or (INC.src_path(root, component) / extra).exists():
        return (
            f'#include "{extra}"  /* hand-written — jm never modifies */\n\n'
        )
    return ""


def _make_component_ctx(component: str, owner: "INC.Owner") -> dict[str, str]:
    csym = CSYM.stem(owner, component)
    # gh-1651: the class name the manifest declares, not only the default.
    # Every caller used to override the seed itself, and the standalone
    # re-render in `_glue.component_ctx` did not -- so `jm apply` registered
    # a `--class-name Renamed` object as `Named`. A caller with a name the
    # manifest does not hold yet (a view, `jm object --class-name` before the
    # component is saved) still overrides after this.
    cls = C.resolved_class_name(INC.manifest(owner), component)
    return {
        "component": component,
        "Component": cls,
        "COMPONENT": component.upper(),
        # gh-1591: the stem the component's C symbols derive from, which
        # only its project's manifest can say -- beside the file stem above,
        # which stays the component's name.
        **CSYM.slots(owner, component),
        # gh-2423: where its native test and benchmark sit, which only its
        # project's `[project] layout` can say.
        **INC.native_slots(owner, component),
        # Default empty; paths with `depends_on` override it (gh-170). Keeps
        # the `<<depends_includes>>` slot from leaking on paths that have no
        # dependency info to inject.
        "depends_includes": "",
        # gh-1486: the Python module every type this component emits is
        # imported from -- the prefix of its `tp_name`, which is where
        # `__module__` comes from and so what pickle imports to find the
        # class. A standalone object's `.so` is `<pkg>/<component>.so`, so
        # the default names that. It is written as two nested slots rather
        # than a value because the package is not known here; `render`
        # sweeps to a fixed point, and every render path sets `package`. A
        # module object's ctx replaces this wholesale with
        # `make_module_ctx`'s value, which is the package its class is
        # re-exported from.
        "module_tp": "<<package>>.<<component>>",
        # Stream-generator slots (gh-201). Default empty so every render path
        # has them — a non-streamable object renders byte-identical, and the
        # streamable paths overwrite these via Ctx.make_stream_ctx.
        "stream_iter_block": "",
        "stream_def_entry": "",
        "stream_tp_iter": "",
        "stream_tp_async": "",
        "stream_type_ready": "",
        "stream_module_ready": "",
        "pyi_stream_typing": "",
        "pyi_stream_methods": "",
        # gh-623: `\nimport os` when a `path` init-param puts `os.PathLike` in
        # the signature; empty otherwise, so an object without one renders
        # byte-identical. make_state_ctx overwrites it.
        "pyi_os_import": "",
        "pyi_any_typing": "",
        "pyi_object_imports": "",
        # gh-644: the runtime class docstring. Seeded here -- the one place
        # every component render path passes through -- with the fixed text
        # this slot replaced, so a path that does not derive (a view, a fresh
        # scaffold with no header yet) renders byte-identically to before.
        # _glue.component_ctx overrides it from create()'s @brief.
        "tp_doc": (f'"{cls} component. Wraps {csym}_state_t."'),
        # gh-543: a standalone object's hand-written `<comp>_ext_extra.c`,
        # #included when it exists. Module objects have had this since the
        # aggregator was introduced; a standalone object had no hook at all,
        # so a property whose value_fn returns a PyObject * -- which needs
        # Python.h and so cannot live in the pure-C core -- had nowhere to go.
        # Seeded here, the one place every component render path passes
        # through, so the five COMPONENT_EXT_C call sites resolve it unchanged.
        "extra_include": "",
        # gh-1997: the prototypes of the object's `[[<obj>.extra_methods]]`
        # functions, above the type whose method table names them. Seeded
        # for the reason `extra_include` is; `make_methods_ctx` fills it.
        "extra_method_protos": "",
        # gh-1117: the process-global rendezvous. Seeded here for the same
        # reason `extra_include` is -- the five COMPONENT_EXT_C call sites
        # each build their own ctx, and an unset slot would leave a literal
        # `/*<<procglobal>>*/` in the C. That happens to be a valid comment,
        # so a missed call site would compile, ship, and silently generate no
        # rendezvous at all; `_glue.component_ctx` computes the real value.
        "procglobal": "",
        # gh-1264: a single=true method's structseq type, created and
        # registered at module init instead of lazily inside the method
        # (which never told the module it existed). Seeded here for the same
        # reason `procglobal` is -- an unset slot leaves a literal
        # `/*<<record_type_ready>>*/`/`/*<<record_add_object>>*/` behind,
        # which compiles (a comment / dead code) and silently ships no
        # registration; `Ctx.make_methods_ctx`'s `record_registrations`
        # computes the real value for any component that has one.
        "record_type_ready": "",
        "record_add_object": "",
        # gh-2344: the [[enum]] values the `.so` publishes as module
        # attributes, and their stub lines. Seeded for the same reason as the
        # record slots; `_glue.component_ctx` computes them from the
        # object's enum tables.
        "enum_publish": "",
        "pyi_enum_publish": "",
        # gh-541/gh-544: destructor slots. Seeded here — the one place every
        # component render path passes through — so no path can leak a literal
        # <<destroy_*>> into generated C. The undeclared values reproduce the
        # pre-gh-541 hardcoded template text byte for byte. This is only a
        # safety net: `ComponentW` is not settled until make_state_ctx has run
        # (a no_state object's prefix gains an `Obj` suffix), so every real
        # path re-runs make_destroy_ctx with the real prefix and the manifest's
        # spec right after that.
        # gh-856: [] not None — this seed runs before any manifest is read
        # and never carries a spec, so there is no `exit` to resolve.
        **Ctx.make_destroy_ctx(
            component, _to_title(component), None, [], csym=csym, lends=False
        ),
        # gh-542: the slots that wrap a reset body — the sacred _core.c
        # function and the generated test defs. Seeded here for the same
        # reason as the destructor slots above: no render path may leak a
        # literal <<reset_c_open>> into generated C. make_state_ctx overwrites
        # them (and blanks them under `no_reset`) on every real path.
        **Ctx._reset_wrapper_slots(component, csym=csym),
    }


def _write_held(
    cfg: dict, root: Path, path: Path, content: str, verb: str = "create"
) -> None:
    """:func:`_write` *path* where the one write guard allows (gh-2906).

    For the shared files a component's scaffold rewrites rather than
    creates -- the package's ``tests/__init__.py``, a make-backend
    ``Makefile`` -- so a file `[project] status_allow` names is kept, with a
    ``keep`` line when the render differs.
    """
    if not C.may_write_module_file(cfg, None, root, path):
        if path.read_text(encoding="utf-8") != content:
            from ._object import kept

            kept(path)
        return
    _write(path, content, verb)


def _write(path: Path, content: str, verb: str = "create") -> None:
    """Write one generated file, refusing to write an unfilled slot.

    gh-1199. `render` leaves an unmatched `<<key>>` as literal text, which is
    right for it — rendering is layered and a slot filled a pass later is
    normal. It is not right for a FILE. `CMAKE_LISTS_MODULE` had two render
    sites (one since gh-2070) and one supplied neither `extra_ext_sources`
    nor `module_comment`, so a module declared `objects = []` was written as

        Python3_add_library(mod MODULE WITH_SOABI mod_ext.c<<extra_ext_sources>>)

    and the damage surfaced much later as a cmake error about a source file
    whose name contains `<<`, with nothing pointing back at a missing context
    key. This is the moment a string becomes an artefact, so it is the moment
    the question can be asked at all — and there is no case where emitting the
    slot text is correct.

    The deliberate markers (`<<IMPLEMENT: …>>`, `<<MANUAL_STUB>>`) are output
    rather than slots and pass through.
    """
    left = R.unfilled_slots(content)
    if left:
        raise ValueError(
            f"refusing to write {path} — it still carries "
            f"{'a slot' if len(left) == 1 else 'slots'} nothing filled: "
            + ", ".join(f"<<{k}>>" for k in sorted(left))
            + "\n  The render context for this file is missing "
            + ("that key" if len(left) == 1 else "those keys")
            + ". Writing it would produce a\n"
            "  file that looks generated and is not — gh-1199, where it "
            "reached cmake as a\n  source filename."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    _textio.write_text(path, content)
    print(f"  {verb}  {path}")


def ensure_parent_packages(
    root: Path, pkg: str, mp: "C.ModulePaths", pypath: str | None = None
) -> list[Path]:
    """Create plain ``__init__.py`` markers for a nested module's parents.

    A dotted module ``dsp.filters`` lives at ``src/<pkg>/dsp/filters/``; the
    intermediate ``dsp`` package needs an ``__init__.py`` for ``pkg.dsp`` to be
    importable. Create-if-missing (never clobbers a hand-edited marker);
    returns the paths newly created. No-op for a flat module (no parents).

    *pypath* overrides the module's own package path with the gh-523
    ``package`` destination (which may itself be nested, e.g. ``dsp/wfm``);
    the parents are then that path's own directory prefixes. The destination
    directory itself is never created here — its ``__init__.py`` is the
    module's re-export file, written (and merged) by the caller.
    """
    created: list[Path] = []
    base = root / "src" / pkg
    parents = (
        [s for s in pypath.replace(".", "/").split("/") if s][:-1]
        if pypath is not None
        else list(mp.parents)
    )
    for depth in range(1, len(parents) + 1):
        init = base.joinpath(*parents[:depth]) / "__init__.py"
        if not init.exists():
            _write(init, R.SUBPACKAGE_INIT_PY)
            created.append(init)
    return created


# ── Core-file body preservation ──────────────────────────────────────────────
# Regenerating commands re-render <comp>_core.h / <comp>_core.c from templates,
# which would otherwise wipe any hand-written algorithm code.  The helpers
# below splice the bodies of an existing core file into freshly rendered
# template text — the same idea as the `static PyObject *` body preservation
# already done for <module>_ext.c, generalised to plain C functions.


def _matching_brace(source: str, open_idx: int) -> int:
    """Return the index just past the '}' that matches the '{' at open_idx."""
    depth = 0
    for i in range(open_idx, len(source)):
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    return len(source)


def _func_span_before_brace(
    source: str, brace_idx: int
) -> tuple[str, int] | None:
    """``(function_name, name_start)`` for the function whose body opens at
    brace_idx.

    Scans back over whitespace, the balanced ``(...)`` parameter list and more
    whitespace, then reads the identifier.  Returns None when the '{' opens
    something that is not a function definition (e.g. an array initialiser,
    whose '{' is preceded by '=').
    """
    i = brace_idx - 1
    while i >= 0 and source[i] in " \t\r\n":
        i -= 1
    if i < 0 or source[i] != ")":
        return None
    depth = 0
    while i >= 0:
        if source[i] == ")":
            depth += 1
        elif source[i] == "(":
            depth -= 1
            if depth == 0:
                break
        i -= 1
    if i < 0:
        return None
    i -= 1
    while i >= 0 and source[i] in " \t\r\n":
        i -= 1
    end = i + 1
    while i >= 0 and (source[i].isalnum() or source[i] == "_"):
        i -= 1
    name = source[i + 1 : end]
    return (name, i + 1) if name else None


# A C comment, either kind. A block comment is only matched closed, so text
# that opens one and never closes it is left as it is.
_C_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)


def _blank_comments(text: str) -> str:
    r"""*text* with every complete comment blanked to spaces, newlines kept.

    How :func:`_decl_start` reads a header (gh-2314). The result is as
    long as *text*, so an offset found in it indexes *text*. A comment can
    sit anywhere a space can -- ``void /* none */ f(void);`` -- so cutting
    at a ``*/`` instead loses whatever code came before the comment.

    *text* must start outside a comment, as a whole header does. String
    literals are not recognised; a declaration has none.

    Examples
    --------
    >>> _blank_comments("void /* x */ f(void);")
    'void         f(void);'
    >>> _blank_comments("int // a;\n/* b\n */ g;")
    'int      \n    \n    g;'
    """
    return _C_COMMENT_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


# A preprocessor directive, with any backslash-continued lines.
_PP_LINE_RE = re.compile(r"^[ \t]*#(?:[^\n]*\\\n)*[^\n]*", re.M)


def _decl_start(head: str) -> "tuple[int, int]":
    r"""Where the declaration that *head* runs into begins.

    *head* is a header up to a declared name. The declaration starts past
    the previous statement, block, brace or preprocessor line, read with
    comments blanked (:func:`_blank_comments`), so a ``;`` in a comment is
    not an end and a comment between the return type and the name is not
    a start (gh-2314). The one reading of "the text before a name that is
    its declaration": :func:`step_def_start` inserts above it and
    :func:`declared_return` reads the type out of it.

    Returns
    -------
    tuple of int
        ``(doc, code)``: *code* is the declaration's first character of
        code; *doc* is the start of the comment ending right before it,
        which documents it, or *code* when there is none.

    Examples
    --------
    >>> h = "int a;\n/* doc; */\nvoid /* x */ f"
    >>> doc, code = _decl_start(h)
    >>> h[doc:code], h[code:]
    ('/* doc; */\n', 'void /* x */ f')
    >>> _decl_start("#include <x.h>\nint g")
    (15, 15)
    """
    mask = _blank_comments(head)
    at = max(mask.rfind(";"), mask.rfind("}"), mask.rfind("{")) + 1
    for m in _PP_LINE_RE.finditer(mask, at):
        at = m.end()
    code = at + len(mask[at:]) - len(mask[at:].lstrip())
    lead = len(head[:code].rstrip())
    for m in _C_COMMENT_RE.finditer(head, at, code):
        if m.end() == lead and m.group(0).startswith("/*"):
            return m.start(), code
    return code, code


def step_def_start(source: str, stem: str) -> "int | None":
    r"""Where the inline ``<stem>_step()`` definition begins in a ``_core.h``
    -- its doc comment if one sits right above it -- or None when the header
    defines no inline step.

    gh-1679: the step is ``static inline`` in the header, so every function
    its body may call has to be declared ABOVE it. This is the point every
    declaration is inserted before. Found by the same scan
    :func:`_extract_core_c_funcs` uses (a ``{`` whose preceding parameter
    list names the function), so a formatter's layout of the signature does
    not matter.

    >>> h = "void a(void);\n\n/** doc */\nstatic inline float\nq_step(float x)\n{ return x; }\n"
    >>> h[step_def_start(h, "q"):].splitlines()[0]
    '/** doc */'
    >>> w = 'extern "C" {\n' + h + "}\n"
    >>> w[step_def_start(w, "q"):].splitlines()[0]
    '/** doc */'
    >>> step_def_start("void a(void);\n", "q") is None
    True

    A comment inside the declaration is part of it (gh-2314):

    >>> c = "int a;\n/** doc */\nfloat /* hot */\nq_step(float x)\n{}"
    >>> c[step_def_start(c, "q"):].splitlines()[0]
    '/** doc */'
    """
    i = 0
    while (brace := source.find("{", i)) != -1:
        end = _matching_brace(source, brace)
        span = _func_span_before_brace(source, brace)
        if span and span[0] == f"{stem}_step":
            # Back to the start of the declaration, with its doc comment:
            # the two stay together.
            return _decl_start(source[: span[1]])[0]
        # A function body is skipped whole; any other block -- the
        # `extern "C" {` wrapping the whole header, a struct -- is stepped
        # INTO, or the step inside it is never seen.
        i = end if span else brace + 1
    return None


def _extract_core_c_funcs(source: str) -> dict[str, str]:
    """Map ``{function_name: definition}`` for a generated <comp>_core.c.

    The captured text runs from the function name through the closing brace
    (parameter list + body) so a hand-edited signature — e.g. a dropped
    ``const`` on a mutating step — is preserved too.  The leading return-type
    line is left to the template.  File-scope initialisers are skipped.
    """
    funcs: dict[str, str] = {}
    i = 0
    while True:
        brace = source.find("{", i)
        if brace == -1:
            break
        end = _matching_brace(source, brace)
        span = _func_span_before_brace(source, brace)
        if span:
            funcs[span[0]] = source[span[1] : end]
        i = end
    return funcs


def _restore_core_c_funcs(new_source: str, preserved: dict[str, str]) -> str:
    """Swap each function in *new_source* for its preserved definition.

    Functions that exist only in *new_source* (freshly scaffolded stubs) keep
    their generated body; functions only in *preserved* are dropped.
    """
    out: list[str] = []
    i = 0
    while True:
        brace = new_source.find("{", i)
        if brace == -1:
            out.append(new_source[i:])
            break
        end = _matching_brace(new_source, brace)
        span = _func_span_before_brace(new_source, brace)
        if span and span[0] in preserved:
            out.append(new_source[i : span[1]])
            out.append(preserved[span[0]])
        else:
            out.append(new_source[i:end])
        i = end
    return "".join(out)


_STRUCT_RE = re.compile(
    r"(typedef struct \{\n)(.*?)(\n\} \w+_state_t;)", re.DOTALL
)
_FIELD_RE = re.compile(r"^\s+.*?(\w+)\s*(?:\[[^\]]*\])?\s*;", re.MULTILINE)


def _merge_struct_fields(new_fields: str, old_fields: str) -> str:
    """Keep *new_fields*, appending any field line from *old_fields* whose name
    is absent — so hand-added struct members survive regeneration without
    dropping fields the template now emits.
    """
    new_names = set(_FIELD_RE.findall(new_fields))
    extra = [
        line
        for line in old_fields.split("\n")
        if (m := _FIELD_RE.match(line)) and m.group(1) not in new_names
    ]
    if not extra:
        return new_fields
    return new_fields.rstrip("\n") + "\n" + "\n".join(extra)


# Qualifiers that decorate a prototype without changing the function it
# declares. The user may add `JM_RESTRICT` (perf) or drop a `const` on a
# mutable buffer param to their hand-tuned header decl; `apply` must treat such
# a decl as the same one it would generate (idempotent) instead of replacing or
# duplicating it (gh-169).
_DECL_QUALIFIER_RE = re.compile(
    r"\b(?:JM_RESTRICT|__restrict__|__restrict|restrict|const)\b"
)


def _normalize_decl(decl: str) -> str:
    """Canonicalize a prototype for identity comparison.

    Strips the decorative qualifiers above and all whitespace, so e.g.
    ``void f(const float *JM_RESTRICT x);`` and ``void f(float *x);`` compare
    equal — same function, differently decorated.
    """
    return re.sub(r"\s+", "", _DECL_QUALIFIER_RE.sub("", decl))


def _with_scaffold_doc(decl: str, doc_members: "dict[str, str]") -> str:
    """Prefix *decl* with jm's doc skeleton when it names a known member.

    A decl jm cannot describe faithfully (see
    :func:`_docstring.scaffold_doc_block`) is returned unchanged rather than
    given an approximate comment.
    """
    m = re.search(r"(\w+)\s*\(", decl)
    if m is None or m.group(1) not in doc_members:
        return decl
    doc = scaffold_doc_block(decl, doc_members[m.group(1)])
    return f"{doc}\n{decl}" if doc else decl


def _reconcile_decl_doc(text: str, decl: str) -> str:
    """*text* with the Doxygen above *decl* matched to *decl*'s parameters.

    gh-1098. A refreshed prototype left the comment above it describing the
    OLD signature — ``@param gain`` for a parameter no longer taken, and
    nothing for the ones now taken. jm injects the declaration, so it owns the
    correspondence between it and the ``@param`` set; it does not own the
    prose, which is why :func:`~._docstring.reconcile_param_docs` only adds,
    drops and reorders lines and never rewrites a description.

    Only a block butted directly against the declaration is touched (blank
    lines between are allowed, anything else is not), so an unrelated comment
    further up is never claimed.
    """
    at = text.find(decl)
    if at == -1:
        return text
    before = text[:at]
    # gh-1257: `.*?` is lazy but not leftmost-shortest across the whole
    # string -- when the nearest `/**` can't reach \Z without hopping over
    # an intervening `*/`, re.search keeps extending that same match past
    # it rather than trying the NEXT `/**` first, engulfing an unrelated
    # earlier function's comment (and prototype) into one bogus "block".
    # `(?:(?!\*/).)*` forbids the body from crossing its own `*/`, so a
    # start position can only close at its own nearest one; if that isn't
    # followed by nothing but whitespace, this position fails outright
    # (no backtracking around the lookahead) and search moves on to the
    # next, closer `/**` -- landing on the block actually butted against
    # `decl`.
    m = re.search(r"(/\*\*(?:(?!\*/).)*\*/)(\s*)\Z", before, re.DOTALL)
    if m is None:
        return text
    block = m.group(1)
    fixed = _docstring.reconcile_param_docs(block, decl)
    if fixed == block:
        return text
    # gh-3018: lines go INSIDE the comment or nowhere. A one-line
    # `/** doc */` came back with its `@param` lines in front of the `/**`,
    # which is not a comment: C the author never wrote, in a sacred header.
    if not (fixed.startswith("/**") and fixed.endswith("*/")):
        return text
    return before[: m.start(1)] + fixed + m.group(2) + text[at:]


_TOKEN_RE = re.compile(r"\w+|[^\w\s]")

#: What a prototype's return type and specifiers are made of. A word outside
#: this set, above a prototype whose return type is being rewritten, may be
#: the author's own (a macro use, an export or attribute macro).
_TYPE_WORDS = frozenset(
    "static inline extern const volatile unsigned signed short long int char"
    " float double void _Complex _Bool struct union enum restrict".split()
)

#: What may stand between a declaration's ``)`` and its ``;`` or ``{`` and is
#: no part of the declaration: attributes, spelled the way C spells them.
_ATTR_HEAD_RE = re.compile(
    r"\s*(?:__attribute__|__declspec|__asm__|__asm|asm|_Alignas|alignas"
    r"|noexcept|throw)\s*\("
)
_ATTR_BRACKETS_RE = re.compile(r"\s*\[\[")
#: An all-capitals word, with or without arguments: an attribute macro
#: (`JM_COLD`, `JM_NOEXCEPT(x)`). Taken as one only after the parameter list.
_ATTR_MACRO_RE = re.compile(r"\s*([A-Z_][A-Z0-9_]*)\b")
_EXTERN_C_RE = re.compile(r'extern\s*"[^"\n]*"\s*\{')


def _after_parens(mask: str, at: int) -> int:
    """Index past the ``)`` that closes the ``(`` just before *at*, or -1."""
    depth = 1
    while at < len(mask):
        depth += {"(": 1, ")": -1}.get(mask[at], 0)
        at += 1
        if not depth:
            return at
    return -1


def _skip_attributes(mask: str, at: int) -> int:
    """Index past the attributes that start at *at*, or -1 if one is open."""
    while True:
        if m := _ATTR_HEAD_RE.match(mask, at):
            at = _after_parens(mask, m.end())
        elif m := _ATTR_BRACKETS_RE.match(mask, at):
            at = mask.find("]]", m.end())
            at = at if at < 0 else at + 2
        elif m := _ATTR_MACRO_RE.match(mask, at):
            at = m.end()
            if paren := re.compile(r"\s*\(").match(mask, at):
                at = _after_parens(mask, paren.end())
        else:
            return at
        if at < 0:
            return -1


class _Use(NamedTuple):
    """One use of a name at file scope, followed by ``(``."""

    kind: str  #: "declaration", "definition" or "unknown"
    first: int  #: first token of what stands before the name
    name: int  #: where the name starts
    close: int  #: past the ``)`` that ends the parameter list
    end: int  #: past the ``;`` (a declaration); else past the attributes


def _file_scope_mask(text: str) -> str:
    """*text*'s code, for reading declarations: comments and literals
    blanked, ``#if 0`` regions blanked, preprocessor lines blanked."""
    from ._ctorsig import _live
    from ._docsync import _code_mask

    return _PP_LINE_RE.sub(
        lambda m: re.sub(r"[^\n]", " ", m.group(0)), _live(_code_mask(text))
    )


def _uses(text: str, fn_name: str) -> "list[_Use]":
    r"""Every use of *fn_name* at file scope that is followed by ``(``.

    Outside every brace but the ``extern "C" {`` that wraps a header: what
    is inside a body, a struct or an initializer is a call or a member, which
    is never a declaration. Each use is sorted into exactly one kind:

    * ``declaration``: after the parameter list and any attributes comes
      ``;``;
    * ``definition``: ``{`` comes;
    * ``unknown``: anything else, which jm cannot tell the meaning of (a
      macro wrapping the declarator, an unknown word after the ``)``).

    A use in a comment, a string, a macro body or a ``#if 0`` region is no
    use. A use with an ``=`` or ``return`` before it is a call in an
    initializer, and is not one either.

    >>> h = "int f(int a);\nint f(int a) __attribute__((x));\n"
    >>> [(u.kind, h[u.first : u.close]) for u in _uses(h, "f")]
    [('declaration', 'int f(int a)'), ('declaration', 'int f(int a)')]
    >>> [u.kind for u in _uses("void g(void)\n{\n    f(1);\n}\n", "f")]
    []
    >>> [u.kind for u in _uses("EXPORT(int f(int a));\n", "f")]
    ['unknown']
    """
    mask = _file_scope_mask(text)
    wrappers = {m.end() - 1 for m in _EXTERN_C_RE.finditer(mask)}
    # Each open brace is pushed with whether it is a wrapper's, so the `}`
    # that closes a wrapper is skipped as its `{` was. The depth is what is
    # left once the wrappers are not counted: a `}` that closes `extern "C"`
    # must not take the depth below the file scope it returns to.
    stack: "list[bool]" = []
    depth = 0
    out: "list[_Use]" = []
    uses = re.compile(r"\b" + re.escape(fn_name) + r"\s*\(")
    events = [(m.start(), m.group(0)) for m in re.finditer(r"[{}]", mask)]
    ev = 0
    for m in uses.finditer(mask):
        while ev < len(events) and events[ev][0] < m.start():
            at, ch = events[ev]
            if ch == "{":
                stack.append(at in wrappers)
                depth += 0 if stack[-1] else 1
            elif stack:
                depth -= 0 if stack.pop() else 1
            ev += 1
        if depth > 0 or mask[max(0, m.start() - 2) : m.start()].endswith(
            ("->", ".")
        ):
            continue
        before_at = max(mask.rfind(c, 0, m.start()) for c in ";{}") + 1
        before = mask[before_at : m.start()]
        first = before_at + len(before) - len(before.lstrip())
        if "=" in before or re.match(r"\s*(?:return|else)\b", before):
            continue
        close = _after_parens(mask, m.end())
        tail = close if close < 0 else _skip_attributes(mask, close)
        nxt = mask[tail : tail + 1] if tail >= 0 else ""
        if tail < 0 or nxt not in (";", "{"):
            out.append(_Use("unknown", first, m.start(), close, max(close, 0)))
        elif nxt == "{":
            out.append(_Use("definition", first, m.start(), close, tail))
        else:
            out.append(_Use("declaration", first, m.start(), close, tail + 1))
    return out


def existing_decl(text: str, fn_name: str) -> "tuple[int, int] | None":
    """The ``(start, end)`` of *text*'s first declaration of *fn_name*.

    None when it has none. The one by-name lookup of a prototype in a sacred
    header: the return-type read of :func:`declared_return`, the getter
    check of `_property` and the replace-or-keep decision in
    :func:`_inject_decls_into_core_h` (through :func:`_decl_edits`) all ask
    :func:`_uses`. A prototype wrapped across lines is found (gh-137), and
    one with attributes before its ``;`` (gh-3018). A definition, which ends
    in ``{``, is never one.

    Examples
    --------
    >>> h = "int acc_set_alpha(acc_state_t *s,\\n    double v);\\n"
    >>> a, b = existing_decl(h, "acc_set_alpha")
    >>> h[a:b].split()[0], h[a:b][-2:]
    ('int', ');')
    >>> existing_decl("void f(void) { }", "f") is None
    True
    """
    for use in _uses(text, fn_name):
        if use.kind == "declaration":
            return use.first, use.end
    return None


def _decl_edits(
    text: str, fn_name: str, want: str, where: str
) -> "list[tuple[int, int, int, str]] | None":
    r"""Every edit that makes *text* declare *fn_name* as *want*, or None.

    gh-3018. None when *text* declares it nowhere, so the caller may add it
    -- unless a use jm cannot read makes that unsafe (`Refusal`, below).
    Otherwise a list, one entry per declaration the compiler may read (the
    ones under ``#ifdef`` and ``#else`` are each one; ``#if 0`` is the
    author's and is left alone), of ``(first, start, end, new)``: replace
    ``text[start:end]`` with *new*, where the prototype begins at *first*
    (``start`` or later, its first token and no earlier) and *end* is past
    the ``)`` of its parameter list. A declaration that already reads as
    *want* is not in the list, and nothing past its ``)`` is ever touched, so
    an attribute before the ``;`` stays.

    Only the prototype changes; what stands above it stays:

    * the tokens before the name end with *want*'s (return type and
      specifiers unchanged): only the name and the parameter list are
      replaced, and the author's layout of the return type stays;
    * otherwise the return type is changing, and what stands above the name
      is replaced as the prototype -- but only if it is made of type words.
      A word of anything else (a macro use, an export or attribute macro)
      may be the author's or the prototype's, and jm cannot tell which.

    Raises
    ------
    _report.Refusal
        Naming *where* and each line, before anything is written, when:

        * a declaration's return type must change beneath something that may
          be the author's;
        * the declarations that must change differ from each other, which
          one manifest cannot explain (an author's ``#ifdef`` between two
          prototypes that are not alike);
        * the name is used at file scope in a way jm cannot read (`_uses`)
          and no declaration shows it already declared.

    >>> h = "A(x)\n/** d */\nfloat _Complex f(int a,\n int b) JM_COLD;\n"
    >>> [(h[:s] + new + h[e:]) for _, s, e, new in
    ...  _decl_edits(h, "f", "float _Complex f(double a);", "h")]
    ['A(x)\n/** d */\nfloat _Complex f(double a) JM_COLD;\n']
    """
    from ._docsync import _code_mask

    uses = _uses(text, fn_name)
    decls = [u for u in uses if u.kind == "declaration"]

    def lines(us: "list[_Use]") -> str:
        return ", ".join(
            f"{where}:{text.count(chr(10), 0, u.name) + 1}" for u in us
        )

    if not decls:
        unknown = [u for u in uses if u.kind == "unknown"]
        if unknown:
            raise _report.Refusal(
                f"{lines(unknown)}: {fn_name}() is used at file scope in a"
                " way jm cannot read (not a declaration, a definition or a"
                " call in a body), so it cannot show that the header does not"
                f" declare it already, and will not add `{want}`. Nothing"
                " was changed. Declare it yourself, or write the use as a"
                " plain prototype."
            )
        return None
    at = re.search(r"\b" + re.escape(fn_name) + r"\s*\(", want)
    if at is None:
        return None
    w_close = _after_parens(want, at.end())
    mask = _code_mask(text)
    asked = _TOKEN_RE.findall(want[: at.start()])
    edits = []
    for u in decls:
        spans = [m.span() for m in _TOKEN_RE.finditer(mask, u.first, u.name)]
        have = [mask[a:b] for a, b in spans]
        if asked and have[len(have) - len(asked) :] == asked:
            first = spans[len(have) - len(asked)][0]
            start, new = u.name, want[at.start() : w_close]
        else:
            foreign = [
                t
                for t in have
                if t not in _TYPE_WORDS
                and t not in asked
                and not t.endswith("_t")
                and t != "*"
            ]
            if foreign:
                raise _report.Refusal(
                    f"{lines([u])}: cannot tell where the prototype of"
                    f" {fn_name}() starts: `{' '.join(have)}` stands above"
                    " its name and may be the author's own (a macro use, an"
                    " export or attribute macro) or part of it, and the"
                    " manifest changes its return type. Nothing was changed."
                    f" Write the prototype as `{want}` yourself, with the"
                    " line kept or removed as you mean."
                )
            first = start = u.first
            new = want[:w_close]
        if _normalize_decl(mask[start : u.close]) == _normalize_decl(new):
            continue
        edits.append((first, start, u.close, new, u))
    if len({_normalize_decl(mask[e[1] : e[2]]) for e in edits}) > 1:
        raise _report.Refusal(
            f"{lines([e[4] for e in edits])}: {fn_name}() is declared"
            " differently where the preprocessor chooses between them, and"
            f" the manifest has one prototype, `{want}`. jm cannot tell how"
            " each is meant to change. Nothing was changed. Make them alike,"
            " or leave one in `#if 0`."
        )
    return [e[:4] for e in edits]


def declared_return(text: str, fn_name: str) -> "str | None":
    """What *text*'s declaration of *fn_name* says it returns, or None.

    Everything before the name, whitespace collapsed, so storage classes and
    export macros come along (``static inline void``, ``DP_API int``): the
    caller asks a question of it, such as whether it ends in ``void``.
    ``None`` is "can't tell" -- no declaration, or none whose return type
    survives taking the comments out -- which is not the same answer as
    ``void``. A comment anywhere in the type is not part of it (gh-2314).

    Examples
    --------
    >>> declared_return("DP_API int dp_x_set_bn(dp_x_t *s, double v);",
    ...                 "dp_x_set_bn")
    'DP_API int'
    >>> declared_return("void *\\nx_buf(x_t *s);", "x_buf")
    'void *'
    >>> declared_return("int other(void);", "x_buf") is None
    True
    >>> declared_return("/* Returns void when unchanged.\\n   Else 1 */\\nint\\n"
    ...                 "x_set(x_t *s,\\n      double v);", "x_set")
    'int'
    >>> declared_return("void /* nothing */ x_set(x_t *s, double v);",
    ...                 "x_set")
    'void'

    """
    # Read back from the name through the whole header, not from where the
    # lookup starts: what stands above can be prose or a macro use. One
    # answer only when every declaration the compiler may read says it:
    # two that differ (under `#ifdef` and `#else`) are "can't tell".
    types = set()
    for use in _uses(text, fn_name):
        if use.kind != "declaration":
            continue
        head = text[: use.name]
        prefix = _blank_comments(head)[_decl_start(head)[1] :]
        types.add(" ".join(prefix.split()))
    return types.pop() or None if len(types) == 1 else None


def reached_texts(path: Path) -> "list[str]":
    """The text of every project header the header *path* reaches through
    its includes, *path* itself not among them (gh-3001).

    The compiler finds these when it reads ``_core.h``, so what they declare
    or define is already there: :func:`_object.include_closure`, the one
    include follower, started at *path*. A header outside the project's
    ``-I`` directory reaches nothing.
    """
    from ._object import include_closure

    inc = INC.inc_dir_containing(path)
    if inc is None or not path.is_file():
        return []
    files = include_closure(inc, path).files
    first = LK.lexical(path)
    return [text for f, (_, text) in files.items() if f != first]


def reached_names(path: Path) -> "frozenset[str]":
    """The names the headers *path* reaches declare (gh-3001): a prototype,
    a ``static inline`` function, a macro, with any signature -- all of them
    mean the name is already declared, so a declaration of it written here
    could only conflict.

    >>> reached_names(Path("/no/native/inc/p/x_core.h"))
    frozenset()
    """
    names: "set[str]" = set()
    for text in reached_texts(path):
        names |= CSYM.declared(text)
    return frozenset(names)


def _macro_defined(text: str, name: str) -> bool:
    """Whether *text* ``#define``s *name*, object-like or function-like: a
    declaration of it would be expanded, not declared.

    >>> _macro_defined("#define f(x) (x)", "f")
    True
    >>> _macro_defined("/* #define f(x) (x) */ int f(int x);", "f")
    False
    """
    from ._docsync import _code_mask

    return bool(
        re.search(
            rf"^[ \t]*#[ \t]*define[ \t]+{re.escape(name)}\b",
            _code_mask(text),
            re.MULTILINE,
        )
    )


def _inject_decls_into_core_h(
    path: Path,
    comp: str,
    decls: "list[str]",
    skip_names: "frozenset[str] | None" = None,
    doc_members: "dict[str, str] | None" = None,
    *,
    family: "C.CoreFamily | None",
) -> bool:
    """Surgically refresh C declarations in an object's ``<comp>_core.h``.

    Splice-free: a declaration whose exact text is already present is left
    alone (idempotent).  A prototype that shares its function *name* with an
    existing single-line decl **replaces** it in place — so a method that
    overrides a builtin (e.g. a parameterised ``reset``) or a refreshed
    signature never produces a duplicate.  Anything genuinely new is inserted
    just before the ``extern "C"`` close (falling back to the header guard).
    The sacred state struct and inline ``step()`` body are never touched.

    gh-632: a replacement **warns**, naming the old and new prototypes. This
    is a rewrite inside a sacred file, and it is not distinguishable from a
    hand edit being discarded — `_apply._refresh_core_h_decls`, the caller,
    documents why replace-by-name is nevertheless the right policy.

    gh-3001: a name that a header this one includes declares (a prototype,
    a ``static inline`` function or a macro, any signature -- the headers
    found by :func:`reached_texts`) is never inserted, and neither is one
    this header ``#define``s as a macro: a second declaration could only
    conflict, and the author's is the one the C was written against.

    skip_names — function names that should NOT be replaced even if a
    declaration with that name already exists.  When the header already
    declares a name in skip_names (with any signature), the incoming decl is
    silently dropped so the user's existing declaration is preserved.

    doc_members — ``{c_function_name: bare_member_name}``.  A decl being
    inserted for the first time gets jm's prose-free Doxygen skeleton above it
    (gh-666) so the author fills prose rather than structure.  Only *new*
    insertions are decorated: a refreshed signature replaces the prototype
    line alone, leaving whatever documentation is already above it untouched,
    so re-running a command never re-stamps a skeleton over authored prose.

    family — the component's `C.CoreFamily`, or None. gh-1310: a family
    member's functions are all defined ``static inline`` by the family macro,
    so every declaration offered is made ``static inline`` to match. Required,
    with no default, on purpose: five of the callers are verbs that `apply`
    replays into its temp tree, and one of them omitting it put a non-static
    prototype into a family member's header. A forgotten argument is now a
    ``TypeError`` rather than a header that happens to compile.

    Returns True if the header changed."""
    if not path.exists():
        return False
    if family is not None:
        from ._context._state import family_declarations

        decls = [family_declarations(d.strip() + "\n").strip() for d in decls]
    text = original = path.read_text(encoding="utf-8")
    # gh-3001: a name a header this one includes already declares -- or a
    # macro of its own -- is not declared again, whatever its signature.
    reached = reached_names(path)
    to_insert: list[str] = []
    for d in decls:
        d = d.strip()
        if not d:
            continue
        m = re.search(r"(\w+)\s*\(", d)
        if m:
            fn_name = m.group(1)
            # gh-133/gh-468: if the header already has an inline (or
            # JM_FORCEINLINE) *definition* of this function, don't append a
            # bare extern declaration — for a `static inline`/`static
            # JM_FORCEINLINE` definition that would violate C11 §6.7.4¶7
            # (conflicting linkage on the same TU); for a non-static one
            # (module-level header-only functions, e.g. doppler's
            # `square_clip`, dropped `static` to silence GCC
            # `-Wstatic-in-inline` for a non-static caller) the definition
            # already satisfies the manifest just the same, so injecting a
            # redundant declaration would only ever be a malformed duplicate.
            # `static` is therefore optional here, not required.
            static_inline_pat = re.compile(
                r"(?:\bstatic\b[^;{]*)?\b(?:inline|JM_FORCEINLINE)\b[^;{]*\b"
                + re.escape(fn_name)
                + r"\s*\(",
                re.MULTILINE,
            )
            # gh-1310: a DEFINITION, which is what the rule is about -- the
            # first of `{` and `;` after the name decides. A macro-family
            # member's header holds `static inline` *declarations* only (the
            # macro defines them), and taking those for definitions froze
            # every one of them at its first render: a template moving from
            # `int16_t` to `int32_t` rewrote the invocation and left each
            # prototype disagreeing with the definition it declares.
            if any(
                (nxt := re.search(r"[{;]", text[m_si.end() :])) is not None
                and nxt.group(0) == "{"
                for m_si in static_inline_pat.finditer(text)
            ):
                continue
            # Replace an existing prototype of the same name (a builtin
            # override or a refreshed signature) -- EVERY one the compiler
            # may read, planned before anything is written (gh-3018) -- and
            # add it only where the header shows it is missing. A decl
            # already present modulo decorative qualifiers (JM_RESTRICT / a
            # dropped const on a mutable buffer) is the same declaration
            # (gh-169): the author's hand-tuned version is left untouched.
            if skip_names and fn_name in skip_names:
                if existing_decl(text, fn_name) is not None:
                    # Name is in skip_names — preserve the existing decl.
                    continue
            edits = _decl_edits(text, fn_name, d, str(path))
            if edits is not None:
                for first, start, end, new in reversed(edits):
                    # gh-632: say so. Reaching here means the header's
                    # prototype differs from the manifest's beyond the
                    # decorative qualifiers `_normalize_decl` forgives, so
                    # this is a real rewrite of a declaration in a *sacred*
                    # file. jm cannot tell an intended manifest change from
                    # a hand edit it is about to discard -- and the author
                    # wants to hear about it either way, because the
                    # definition in `_core.c` and every call site still use
                    # the old prototype. Silent, the next build fails
                    # somewhere else entirely.
                    _report.warn(
                        f"{path}: replacing the declaration of"
                        f" {fn_name}() to match the manifest\n"
                        "    was: "
                        f"{text[first : max(end, text.find(';', end) + 1)].strip()}\n"
                        f"    now: {d}\n"
                        "  The definition in _core.c and any call sites"
                        " still use the old prototype. If the header was"
                        " right, update the manifest instead -- this"
                        " refresh runs on every apply.",
                        # Advisory: apply performs the replacement.
                        gates=False,
                    )
                    text = _reconcile_decl_doc(
                        text[:start] + new + text[end:],
                        text[first:start] + new,
                    )
                continue
            if fn_name in reached or _macro_defined(text, fn_name):
                continue
        to_insert.append(d)
    if to_insert:
        if doc_members:
            # Blank line *between* batched decls only -- a comment block butted
            # against the preceding declaration reads as documenting it. The
            # first entry needs none: the insertion point already follows the
            # template's own spacing.
            to_insert = [
                (("\n" if i else "") + _with_scaffold_doc(d, doc_members))
                for i, d in enumerate(to_insert)
            ]
        block = "\n".join(to_insert) + "\n"
        cpp_end = "#ifdef __cplusplus\n}\n#endif"
        # gh-1679: above the inline step, which may call any of them.
        step_at = step_def_start(text, CSYM.stem(path, comp))
        if step_at is not None:
            text = text[:step_at] + block + "\n" + text[step_at:]
        elif cpp_end in text:
            text = text.replace(cpp_end, f"{block}{cpp_end}", 1)
        else:
            guard = f"#endif /* {CSYM.upper(path, comp)}_CORE_H */"
            text = text.replace(guard, f"{block}{guard}", 1)
    if text == original:
        return False
    _textio.write_text(path, text)
    return True


#: The tag on an ``#include`` jm wrote for a ``depends_on`` entry (gh-2954).
#: It is how jm knows which line is its own, so it can take that line back
#: when the entry goes ``test_only`` or is removed, and leave the author's.
DEP_MARK = "jm:depends_on"
#: The tag on an ``#include`` jm wrote for a param's ``header`` (gh-2962). It
#: names the path, so `status` can tell the line jm wrote from the author's
#: and list it once no param names it. Nothing removes a line so tagged: jm
#: cannot prove no C still uses the header.
HEADER_MARK = "jm:header"

# One include line: its delimiters, the path, and whatever follows it.
_INCLUDE_LINE_RE = re.compile(
    r"^[ \t]*(?P<hash>#)[ \t]*include[ \t]*"
    r'(?P<open>["<])(?P<path>[^">\n]+)(?P<close>[">])'
    r"(?P<tail>[^\n]*)(?:\n|\Z)",
    re.MULTILINE,
)
# The tag, and the dependency it names.
_DEP_TAG = rf"/\*[ \t]*{DEP_MARK}[ \t]+([\w.-]+)[ \t]*\*/"
# The param-header tag (gh-2962), and the path it names.
_HEADER_TAG = rf"/\*[ \t]*{HEADER_MARK}[ \t]+([^\s*]+)[ \t]*\*/"
_HEADER_TAIL_RE = re.compile(rf"[ \t]*{_HEADER_TAG}[ \t]*")
# What follows the path on a line exactly as jm writes it.
_DEP_TAIL_RE = re.compile(rf"[ \t]*{_DEP_TAG}[ \t]*")


def _dep_stem(name: str) -> str:
    """A dependency's name without ``_core``: ``lo_core`` and ``lo`` are one
    library (gh-130)."""
    return name[:-5] if name.endswith("_core") else name


def _include_lines(text: str) -> "list[tuple[re.Match, str, str]]":
    """Every include of *text* that the compiler reads, as ``(match, path,
    tail)``. One inside a comment is not an include."""
    from ._docsync import _code_mask

    mask = _code_mask(text)
    return [
        (m, m.group("path"), m.group("tail"))
        for m in _INCLUDE_LINE_RE.finditer(text)
        if mask[m.start("hash")] == "#"
    ]


def _names_its_header(m: "re.Match", dep: str, owner: "INC.Owner") -> bool:
    """Whether the include *m* is spelled as jm spells *dep*'s header: in
    quotes, and the path :func:`_incpath.core_include` gives under *owner*'s
    layout (gh-2954).

    That is the one function the writers spell it with, so it follows the
    layout the project has now: flat, ``<pkg>/``, or nested under the
    module's package. A move jm makes (`upgrade`, a layout change) respells
    the line along with the header, tag and all. A line spelled any other
    way is not one jm can prove it wrote.
    """
    quoted = (m.group("open"), m.group("close")) == ('"', '"')
    return quoted and m.group("path") == INC.core_include(dep, owner)


def _core_h_includes(
    root: Path, entries: list, extra: "tuple | list" = ()
) -> "list[tuple[str, str]]":
    """``(path, line)`` for each ``#include`` jm writes into a ``_core.h``.

    The one list for every writer: the two scaffold renders and the
    reconcile `apply` and `view` run.

    Parameters
    ----------
    root : Path
        The project root.
    entries : list
        Raw ``depends_on`` entries. A ``test_only`` one gets no include
        (`_config.shipped_deps`, gh-2954): the public header must not name
        what the core does not link. One naming a bare OBJECT-library
        target (``lo_core``, with no ``lo_core/lo_core_core.h``) is skipped,
        so a link-only dependency never injects a broken include (gh-170).
        Each line is tagged with :data:`DEP_MARK`.
    extra : list, optional
        Method and init params' ``header`` paths (gh-432), written as the
        author spelled them and tagged with :data:`HEADER_MARK` (gh-2962);
        skipped when the file is absent or a dependency's line already
        includes it.
    """
    out: "list[tuple[str, str]]" = []
    for name in C.dep_names(C.shipped_deps(entries)):
        if INC.core_h(root, name).exists():
            inc = INC.core_include(name, root)
            # gh-2962: one line is both a dependency's header and a param's:
            # while a param names it the param rule wins, so dropping the
            # dependency keeps a line a param still needs.
            mark = (
                f"{HEADER_MARK} {inc}"
                if inc in extra
                else (f"{DEP_MARK} {name}")
            )
            out.append((inc, f'#include "{inc}" /* {mark} */'))
    for h in extra:
        if INC.resolve(root, h).exists() and h not in dict(out):
            out.append((h, f'#include "{h}" /* {HEADER_MARK} {h} */'))
    return out


def _drop_dep_includes(
    text: str,
    entries: list,
    extra: "tuple | list" = (),
    *,
    owner: "INC.Owner",
) -> "tuple[str, list[str]]":
    r"""*text* without the includes jm wrote for dependencies that no longer
    ship, and the paths taken out (gh-2954).

    Only a line exactly as jm writes it goes: in quotes, naming the header
    of the dependency its tag names (:func:`_names_its_header`), with the tag
    and nothing else. An untagged include is the author's, and so is a tagged
    one they wrote more on, repointed or re-bracketed. One whose path a
    param's ``header`` (*extra*) also names stays: it is still needed.

    >>> o = {"project": {"name": "p", "schema": "8"}}
    >>> h = ('#include "p/a/a_core.h" /* jm:depends_on a */\n'
    ...      '#include "p/a/a_core.h"\n')
    >>> _drop_dep_includes(h, [{"name": "a", "test_only": True}], owner=o)
    ('#include "p/a/a_core.h"\n', ['p/a/a_core.h'])
    >>> _drop_dep_includes(h, ["a_core"], owner=o)[1]
    []
    >>> for edited in ('"p/b/b.h"', "<p/a/a_core.h>"):
    ...     line = f"#include {edited} /* jm:depends_on a */\n"
    ...     print(_drop_dep_includes(line, [], owner=o)[1])
    []
    []
    """
    keep = {_dep_stem(n) for n in C.dep_names(C.shipped_deps(entries))}
    gone: "list[str]" = []
    for m, path, tail in reversed(_include_lines(text)):
        tag = _DEP_TAIL_RE.fullmatch(tail)
        if (
            tag
            and _names_its_header(m, tag.group(1), owner)
            and _dep_stem(tag.group(1)) not in keep
            and path not in extra
        ):
            text = text[: m.start()] + text[m.end() :]
            gone.insert(0, path)
    return text, gone


def _retag_includes(
    text: str, entries: list, extra: "tuple | list", *, owner: "INC.Owner"
) -> str:
    """*text* with each include exactly as jm writes it re-tagged for who
    needs it now (gh-2962).

    A line tagged for a dependency while a param also names its header takes
    :data:`HEADER_MARK`: the param rule wins, so the line outlives the
    dependency. A line tagged for a header, once no param names it but a
    shipped dependency's header is that path, takes :data:`DEP_MARK` back, so
    gh-2954 works as it does when no param is involved. Only a line jm
    provably wrote -- quoted, its tag alone after the path, the tag naming
    that path -- is touched; an edited or untagged line never is.
    """
    ships = {
        INC.core_include(n, owner): n
        for n in C.dep_names(C.shipped_deps(entries))
    }
    for m, path, tail in reversed(_include_lines(text)):
        quoted = (m.group("open"), m.group("close")) == ('"', '"')
        if not quoted:
            continue
        new = ""
        if (tag := _DEP_TAIL_RE.fullmatch(tail)) and path in extra:
            if _names_its_header(m, tag.group(1), owner):
                new = f" /* {HEADER_MARK} {path} */"
        elif (tag := _HEADER_TAIL_RE.fullmatch(tail)) and path not in extra:
            if tag.group(1) == path and path in ships:
                new = f" /* {DEP_MARK} {ships[path]} */"
        if new:
            text = text[: m.start("tail")] + new + text[m.end("tail") :]
    return text


def unneeded_includes(
    root: Path, cfg: dict, comp: str, only: "set[str] | None" = None
) -> "list[tuple[int, str]]":
    """``(line, path)`` for each include in *comp*'s ``_core.h`` that no
    param, view or dependency names (gh-2962).

    The one reader for `status` and for the note `jm remove` prints. With
    *only* None these are the lines tagged :data:`HEADER_MARK` (the ones jm
    wrote for a param); with a set, any include whose path is in it, tagged
    or not -- an earlier jm wrote none. Includes are read as code, whatever
    their spelling.
    """
    path = INC.core_h(root, comp, cfg)
    if not path.is_file():
        return []
    named = set(C.param_headers(cfg, comp)) | set(
        K.header_values(cfg.get(comp))
    )
    named |= {
        INC.core_include(n, cfg)
        for n in C.dep_names(C.shipped_deps(C.depends_on_raw(cfg, comp)))
    }
    text = path.read_text(encoding="utf-8")
    return [
        (text.count("\n", 0, m.start("hash")) + 1, inc)
        for m, inc, tail in _include_lines(text)
        if inc not in named
        and (re.search(_HEADER_TAG, tail) if only is None else inc in only)
    ]


def unlinked_includes(
    root: Path, cfg: dict
) -> "list[tuple[str, int, str, str, str]]":
    """``(rel, line, dep, why, header)`` for each include in a public
    ``_core.h`` that jm will not take out and cannot vouch for (gh-2954,
    gh-2962).

    A param header's include (tagged :data:`HEADER_MARK`) that no param, view
    or dependency names any more has *header* set and *dep* empty
    (:func:`unneeded_includes`). jm never removes it -- it cannot prove
    nothing in the C uses the header -- so it is the author's to delete once
    nothing does. A dependency's row has *header* empty.

    An untagged include of a ``test_only`` dependency's header (what a jm
    before gh-2954 wrote and what an author writes look the same), a tagged
    line the author has added to for a dependency that does not ship, and a
    tagged line that no longer names that dependency's header as jm spells
    it. A line exactly as jm writes it is `apply`'s to remove, and `status`
    reports that header as STALE.
    """
    found = []
    for comp in C.object_order(cfg):
        # gh-2116: a `no_generate` module's object keeps its header by hand.
        if C.hand_written_module(cfg, comp) is not None:
            continue
        path = INC.core_h(root, comp, cfg)
        if not path.is_file():
            continue
        shipped = {_dep_stem(n) for n in C.depends_on(cfg, comp)}
        test_only = {
            INC.core_include(n, cfg): n
            for n in C.dep_names(C.test_only_deps(C.depends_on_raw(cfg, comp)))
            if _dep_stem(n) not in shipped
        }
        extra = C.param_headers(cfg, comp)
        rel = path.relative_to(root).as_posix()
        for line, inc in unneeded_includes(root, cfg, comp):
            why = (
                f"no param, view or dependency names '{inc}' now; delete "
                "it once nothing in your C uses the header"
            )
            found.append((rel, line, "", why, inc))
        text = path.read_text(encoding="utf-8")
        for m, inc, tail in _include_lines(text):
            if inc in extra:
                continue
            if re.search(_HEADER_TAG, tail):
                continue
            tag = re.search(_DEP_TAG, tail)
            if tag:
                dep = tag.group(1)
                ours = _names_its_header(m, dep, cfg)
                gone = _dep_stem(dep) not in shipped
                if ours and (_DEP_TAIL_RE.fullmatch(tail) or not gone):
                    continue
            elif inc in test_only:
                dep, ours, gone = test_only[inc], True, True
            else:
                continue
            why = (
                f"'{dep}' is test_only or no longer declared"
                if ours and gone
                else f"tagged '{dep}', but not the include jm writes for it"
            )
            line = text.count("\n", 0, m.start()) + 1
            found.append((rel, line, dep, why, ""))
    return found


def omitted_param_headers(root: Path, cfg: dict) -> "list[tuple]":
    """``(param, header, C type, core, note)`` for each param whose ``header``
    jm leaves out of the ``_core.h`` naming its type: the file is not under
    ``native/inc`` (gh-3003). *note* is the advisory every command prints.

    :func:`_core_h_includes` decides, for *root* itself: the copy `status`
    replays on holds no submodule and no ``dist/``. Quiet where *core* includes
    the header or names the type, other than in what jm writes of it: ``T *``,
    or the end of a dotted capsule name.
    """
    # Still to be written by jm: `status`'s MISSING, not this.
    generated = {INC.core_include(c, cfg) for c in C.object_order(cfg)}
    # A producer's own C includes its header too: only writing it helps.
    producers = {INC.core_include(c, cfg) for c in C.components(cfg)} | {
        C.handle_header_resolved(cfg, m)
        for m in C.modules(cfg)
        if C.is_handle_module(cfg, m)
    }
    out = []
    for comp in C.object_order(cfg):
        path, core = INC.core_h(root, comp, cfg), INC.core_rel(comp, cfg)
        # A note must not fail a command: a Latin-1 comment is the author's.
        text = (
            path.read_text(encoding="utf-8", errors="replace")
            if path.is_file()
            else ""
        )
        included = {spelled for _m, spelled, _tail in _include_lines(text)}
        for who, header, ctype in C.param_header_rows(cfg, comp):
            names = set(re.findall(r"\w+", ctype)) - _NON_TYPE_WORDS
            if (
                not names
                or header in generated | included
                or _core_h_includes(root, [], [header])
                or any(
                    re.search(
                        rf"(?<![\w.]){n}\b(?!\s*(?:const\s*)?\*(?!/))", text
                    )
                    for n in names
                )
            ):
                continue
            note = (
                f"`{comp}` {who} is a `{ctype}` from {header}, and there is no"
                f" {INC.INC_DIR}/{header}, so {core} does not #include it."
                " Write that file and run `jm apply`"
            )
            if header not in producers:
                note += (
                    "; or, if the type comes from elsewhere, declare or"
                    f" include it in {core}, naming the type there"
                )
            out.append((f"`{comp}` {who}", header, ctype, core, f"{note}."))
    return out


#: C words that name no type a header could provide: what is left of a
#: param's ``type`` once these are gone is the names it needs declared.
_NON_TYPE_WORDS = frozenset(
    "const volatile restrict struct union enum unsigned signed long short "
    "int char float double void _Bool _Complex size_t ssize_t ptrdiff_t "
    "bool int8_t int16_t int32_t int64_t uint8_t uint16_t uint32_t uint64_t "
    "intptr_t uintptr_t".split()
)

#: The standard headers, which declare none of a project's own types: an
#: include of one leaves no doubt about where a name came from.
_STD_HEADERS = frozenset(
    "assert complex ctype errno float inttypes limits math signal stdarg "
    "stdbool stddef stdint stdio stdlib string time".split()
)


def _cycle_through(root: Path, core_h: Path, inc: str) -> "list[Path] | None":
    """The include chain from the header *inc* back to *core_h*, ``inc``
    first and *core_h* last, or ``None`` when *inc* does not reach it."""
    from ._object import include_closure

    top = INC.resolve(root, inc)
    files = include_closure(INC.inc_dir(root), top).files
    # gh-2947: the same file, whatever name the chain reached it by.
    here: "Path | None" = next(
        (f for f in files if core_h.exists() and f.samefile(core_h)), None
    )
    if here is None:
        return None
    chain = []
    while here is not None:
        chain.append(here)
        here = files[here][0]
    return chain[::-1]


def _cycle_verdict(root: Path, core_h: Path, ctypes: "list[str]") -> str:
    """What to do about writing an include into *core_h* that includes it
    back (gh-3001): ``"have"`` when the core already gets the types the
    include is there for, ``"missing"`` when it provably does not,
    ``"unknown"`` when jm cannot tell.

    Every name the *ctypes* spell is looked for in what the core declares
    and in the headers it includes. Only when nothing the core reads is out
    of jm's sight is a name not found "missing": an include no project file
    answers, and that is not a standard header, may declare it.
    """
    from ._docsync import _code_mask
    from ._object import include_closure

    mask = _code_mask(core_h.read_text(encoding="utf-8"))
    for t in reached_texts(core_h):
        mask += "\n" + _code_mask(t)
    declared = CSYM.declared(mask)
    need: "set[str]" = set()
    tags: "set[str]" = set()
    for ctype in ctypes:
        tags |= set(re.findall(r"\b(?:struct|union|enum)\s+(\w+)", ctype))
    for ctype in ctypes:
        need |= (
            set(re.findall(r"[A-Za-z_]\w*", ctype)) - _NON_TYPE_WORDS - tags
        )
    if not need and not tags:
        return "unknown"
    tagged = {
        t for t in tags if re.search(rf"\b(?:struct|union|enum)\s+{t}\b", mask)
    }
    if need <= declared and tags <= tagged:
        return "have"
    closure = include_closure(INC.inc_dir(root), core_h)
    unseen = {
        i
        for i in closure.opaque
        if not (i.endswith(".h") and i[:-2] in _STD_HEADERS)
    }
    return "unknown" if unseen else "missing"


def _guard_cycle(
    root: Path, core_h: Path, inc: str, ctypes: "list[str]"
) -> bool:
    """Whether to write the include of *inc* into *core_h*, which it would
    include back (gh-3001).

    A header that includes ``_core.h``, directly or through others, is read
    before the types ``_core.h`` declares, or leaves ``_core.h`` without the
    ones it includes it for: one of the two breaks, by the order a
    translation unit meets them. So jm writes no such line.

    - ``_core.h`` already has the types: nothing is written, nothing said.
    - It provably lacks one: a :class:`_report.Refusal` before anything is
      written, naming the cycle and how to cut it.
    - jm cannot tell (a name only an include it cannot read could declare):
      nothing is written and the same text is a warning.
    """
    chain = _cycle_through(root, core_h, inc)
    if chain is None:
        return True
    verdict = _cycle_verdict(root, core_h, ctypes)
    if verdict == "have":
        return False
    names = [LK.name_in(p, root) or p.as_posix() for p in chain]
    cycle = " -> ".join([*names, names[0]])
    rel = LK.name_in(core_h, root) or core_h.as_posix()
    named = ", ".join(f"`{t}`" for t in ctypes) or "its types"
    cut = (
        f"Break the cycle: forward-declare the type in {rel}"
        " (`typedef struct <tag> <name>;`), or take the include of"
        f" {rel} out of the chain."
    )
    if verdict == "missing":
        raise _report.Refusal(
            f'{rel} needs #include "{inc}" for {named}, but that header'
            f" includes {rel} back ({cycle}), so one of them is read before"
            f" the other's types. jm does not write the include. {cut}"
        )
    _report.warn(
        f'{rel} may need #include "{inc}" for {named}, but that header'
        f" includes {rel} back ({cycle}). jm cannot tell whether {rel}"
        f" already has the types, and does not write the include. {cut}",
        gates=False,
    )
    return False


def _inject_includes_into_core_h(
    path: Path,
    comp: str,
    entries: list,
    extra: "tuple | list" = (),
    *,
    root: Path,
) -> bool:
    """Bring a ``_core.h``'s dependency includes up to the manifest.

    gh-170: ``depends_on`` links a component against another's OBJECT lib,
    but the dependent's header also *uses* the dependency's types (e.g. an
    opaque ``lfsr_state_t *`` field), so it must include the dependency's
    header to compile. *entries* is the raw ``depends_on`` list and *extra*
    the params' ``header`` paths; what is written for them is
    :func:`_core_h_includes`.

    A missing include is placed after the last existing ``#include`` at the
    top of the header; one already present, tagged or not, is left as it is.
    gh-2954: an include jm tagged for a dependency that no longer ships is
    removed (:func:`_drop_dep_includes`). gh-3001: *extra* may map each
    header to the types its params spell (`_config.param_header_types`), and
    a header that includes this one back is not written
    (:func:`_guard_cycle`). The sacred struct and inline ``step()`` body are
    never touched. Returns True if changed.
    """
    if not path.exists():
        return False
    original = path.read_text(encoding="utf-8")
    text, gone = _drop_dep_includes(original, entries, extra, owner=root)
    for inc in gone:
        print(f"  note: removed jm's #include of '{inc}' from {path}")
    text = _retag_includes(text, entries, extra, owner=root)
    ctypes = extra if isinstance(extra, dict) else {}
    missing = [
        line
        for inc, line in _core_h_includes(root, entries, extra)
        if f'#include "{inc}"' not in text
        and (inc not in ctypes or _guard_cycle(root, path, inc, ctypes[inc]))
    ]
    if missing:
        block = "\n".join(missing)
        incs = list(
            re.finditer(r"^#include\s+[\"<][^\n]*$", text, re.MULTILINE)
        )
        if incs:
            pos = incs[-1].end()
            text = text[:pos] + "\n" + block + text[pos:]
        else:  # no includes yet: before the extern "C"
            anchor = "#ifdef __cplusplus"
            if anchor in text:
                text = text.replace(anchor, f"{block}\n\n{anchor}", 1)
    if text == original:
        return False
    _textio.write_text(path, text)
    return True


def _inject_struct_field(path: Path, comp: str, field_decl: str) -> bool:
    """Surgically insert a member into the ``<comp>_state_t`` struct.

    Additive and splice-free: the field is placed just before the struct's
    closing ``} <comp>_state_t;`` and skipped if already present (idempotent).
    Used for field-backed properties, whose member needs no ``create``/
    ``reset`` wiring (it is set via the property setter, not the constructor),
    so it can be added without rebuilding the sacred lifecycle.  Returns True
    if the header changed."""
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    if field_decl.strip() in text:
        return False
    # Match the struct's closing brace line WITH its own leading whitespace, so
    # we preserve that indent and align the new field to the struct's existing
    # members. gh-511: the old bare-substring `} <comp>_state_t;` replace left
    # the brace's indent stuck in front of the field (double-indented it) and
    # de-indented the closing brace — mangling any struct nested inside an
    # `extern "C"` block (e.g. doppler's acq_state_t).
    # The SYMBOL stem (gh-1591): the struct is `<p>_<comp>_state_t` under a
    # c_prefix, and the bare match silently added nothing.
    close_re = re.compile(
        rf"^([ \t]*)\}}[ \t]*{re.escape(CSYM.stem(path, comp))}_state_t;",
        re.MULTILINE,
    )
    m = close_re.search(text)
    if not m:
        return False
    brace_indent = m.group(1)
    # Indent the field to match the last member above the brace (any struct
    # style); fall back to brace_indent + two spaces for an empty struct.
    field_indent = brace_indent + "  "
    for line in reversed(text[: m.start()].splitlines()):
        if line.strip():
            lead = line[: len(line) - len(line.lstrip())]
            if len(lead) > len(brace_indent):
                field_indent = lead
            break
    text = (
        text[: m.start()]
        + f"{field_indent}{field_decl.strip()}\n"
        + text[m.start() :]
    )
    _textio.write_text(path, text)
    return True


_DECL_RE = re.compile(r"^[A-Za-z_][^{}]*\([^{}]*\);$")


def _function_bodies_blanked(text: str) -> str:
    r"""*text* with every function body's contents replaced by spaces.

    A body is a ``{`` whose last significant character before it is ``)``,
    through its matching ``}`` -- found on `_docsync`'s comment/string mask, so
    a brace in a comment or a string literal cannot open or close one.
    Newlines survive, so line numbers and every line outside a body are
    unchanged. Nested bodies (a block inside a body) go with their parent.

    Examples
    --------
    >>> print(_function_bodies_blanked(
    ...     "static inline int f(int x)\n{\n    g(x);\n}\nint h(void);\n"
    ... ).replace(" ", "."))
    static.inline.int.f(int.x)
    {
    .........
    }
    int.h(void);
    <BLANKLINE>
    """
    from ._docsync import _code_mask, _match_brace

    mask = _code_mask(text)
    out = list(text)
    i = 0
    while True:
        m = re.compile(r"\)\s*\{").search(mask, i)
        if not m:
            break
        open_idx = m.end() - 1
        close_idx = _match_brace(mask, open_idx)
        if close_idx < 0:
            break
        for k in range(open_idx + 1, close_idx):
            if out[k] != "\n":
                out[k] = " "
        i = close_idx + 1
    return "".join(out)


def _core_h_decl_lines(text: str) -> "list[str]":
    r"""Extract single-line C function prototypes from a rendered header.

    A prototype contains ``(`` and ends in ``);`` on one line; struct fields
    (no ``(``), the closing ``} <comp>_state_t;``, and inline definitions
    (which carry ``{``) are excluded.  Used by ``jm apply`` to inject any
    declaration the manifest implies that the user's header is missing —
    additively, never re-rendering the sacred struct/``step()``.

    gh-1362: only lines OUTSIDE a function body are considered. A statement
    such as ``free(state);`` also contains ``(`` and ends in ``);``, and a
    header-only component's render (gh-1311) is full of ``static inline``
    bodies -- so its statements came back as "declarations". In an untouched
    header each already appeared in the real file, inside its body, so nothing
    was injected; the moment an author moved a body out of the header, as a
    macro family does (gh-1310), `apply` injected its statements at file scope
    and the header stopped compiling.

    Examples
    --------
    >>> _core_h_decl_lines(
    ...     "void q_destroy(q_state_t *state);\n"
    ...     "static inline void\nq_destroy2(q_state_t *state)\n{\n"
    ...     "    free(state);\n}\n"
    ... )
    ['void q_destroy(q_state_t *state);']
    """
    return [
        line
        for raw in _function_bodies_blanked(text).splitlines()
        if _DECL_RE.match(line := raw.strip())
    ]


def keep_umbrella_guard(text: str, on_disk: str, cfg: dict) -> str:
    """*text*, the umbrella header jm renders for *cfg*, with the include
    guard of *on_disk* where that is the prefixed spelling (gh-3120).

    The umbrella's guard is ``<PKG>_H``, the bare package name. Under a
    ``[project] c_prefix`` that differs from it, that is the one macro the
    umbrella defines outside the project's namespace, and a project that
    respelled it ``<PREFIX>_<PKG>_H`` had `apply` write the bare one back.
    Both spellings are accepted now: the file on disk says which, so an
    existing project keeps its guard until it changes that line itself.
    Any other guard is drift, as it always was -- a package that is renamed
    must not keep the old name's.

    Only a guard whose ``#ifndef`` and ``#define`` agree is kept: half an
    edit guards nothing, and `apply` repairs it to the bare spelling.

    Examples
    --------
    >>> cfg = {"project": {"name": "mylib", "c_prefix": "dp"}}
    >>> bare = "#ifndef MYLIB_H\\n#define MYLIB_H\\n#endif /* MYLIB_H */\\n"
    >>> mine = bare.replace("MYLIB_H", "DP_MYLIB_H")
    >>> print(keep_umbrella_guard(bare, mine, cfg), end="")
    #ifndef DP_MYLIB_H
    #define DP_MYLIB_H
    #endif /* DP_MYLIB_H */
    >>> keep_umbrella_guard(bare, bare, cfg) == bare
    True
    >>> other = bare.replace("MYLIB_H", "OTHER_H")
    >>> keep_umbrella_guard(bare, other, cfg) == bare
    True
    """
    bare = f"{C.project_name(cfg).upper()}_H"
    prefixed = f"{CSYM.upper(cfg, C.project_name(cfg))}_H"
    if prefixed == bare or not re.search(
        rf"^#ifndef {prefixed}\n#define {prefixed}$", on_disk, re.M
    ):
        return text
    return re.sub(rf"\b{bare}\b", prefixed, text)


def umbrella_lines(cfg: dict) -> "list[str]":
    """Every ``#include`` line the umbrella header of *cfg* has, in order.

    The one answer `apply`, the verbs and the re-sort share (gh-3133): the
    components' headers, then ``[project] umbrella_include``.

    >>> umbrella_lines({
    ...     "project": {"name": "p", "schema": "8",
    ...                 "umbrella_include": ["crc.h"]},
    ...     "o": {},
    ...     "module": {"m": {"objects": [], "functions": [{"name": "f"}]}},
    ... })
    ['#include "p/o/o_core.h"', '#include "p/m/m_core.h"', '#include "p/crc.h"']
    """
    return [
        f'#include "{INC.core_include(c, cfg)}"'
        for c in C.umbrella_components(cfg)
    ] + [f'#include "{INC.include(h, cfg)}"' for h in C.umbrella_include(cfg)]


def add_umbrella_lines(text: str, lines: "list[str]") -> str:
    """*text*, an umbrella header, with each of *lines* it lacks added last,
    for the caller to sort (:func:`order_umbrella_includes`). No ``#endif``
    to add before leaves it alone.

    >>> text = '#include "a.h"\\n\\n#endif\\n'
    >>> print(add_umbrella_lines(text, ['#include "b.h"']), end="")
    #include "a.h"
    <BLANKLINE>
    #include "b.h"
    <BLANKLINE>
    #endif
    """
    have = set(text.splitlines())
    new = "".join(f"{ln}\n\n" for ln in lines if ln not in have)
    at = text.rfind("#endif")
    if not new or at == -1:
        return text
    return text[:at] + new + text[at:]


def order_umbrella_includes(text: str, cfg: dict) -> str:
    """*text*, the umbrella header of the project *cfg* describes, with its
    includes in :func:`umbrella_lines`' order (gh-1985, gh-3133).

    The include lines are sorted among the lines they already occupy, so the
    blank line after each and everything around them stay put; a line the
    order does not name keeps its place. `apply` sorts the replay's umbrella
    with this before writing it, and :func:`insert_umbrella_include` sorts
    what it inserted, so the two cannot disagree on where an include goes.

    >>> cfg = {"project": {"name": "p", "schema": "8"}, "o": {}, "q": {}}
    >>> text = '#include "p/q/q_core.h"\\n\\n#include "p/o/o_core.h"\\n'
    >>> print(order_umbrella_includes(text, cfg), end="")
    #include "p/o/o_core.h"
    <BLANKLINE>
    #include "p/q/q_core.h"
    """
    rank = {ln: i for i, ln in enumerate(umbrella_lines(cfg))}
    lines = text.splitlines(keepends=True)
    slots = [i for i, ln in enumerate(lines) if ln.rstrip("\r\n") in rank]
    for i, ln in zip(
        slots,
        sorted(
            (lines[i] for i in slots), key=lambda s: rank[s.rstrip("\r\n")]
        ),
    ):
        lines[i] = ln
    return "".join(lines)


def settle_aggregate_order(root: "Path") -> "list[Path]":
    """Re-sort the root CMakeLists' wiring and the umbrella header's includes
    into the order the manifest on disk gives them; return what changed.

    For a command that changes that order without adding anything (gh-1985):
    ``migrate-to-fragments`` and ``split-objects`` move sections into
    fragments, and a split layout loads its fragments sorted by path, so the
    manifest's order -- and with it the order `apply` writes both files in --
    is no longer the one the files were written in. Without this, the
    command that promises an unchanged project left ``status --check`` red
    on two files it never mentioned.

    The umbrella's includes are re-sorted (:func:`order_umbrella_includes`):
    no line is added or dropped. The root CMakeLists' component and module
    sections are spliced from a replay, exactly as `apply` splices them
    (:func:`_apply._splice_cmake_components`), because their content follows
    the order too, not only their sequence (gh-2434): a ``target_sources``
    line folding a core that several components depend on sits in the block
    of whichever of them the replay reaches first, so a re-sort that moved
    blocks whole kept it under the wrong one. Measured on doppler
    (2026-11-01): 35 module fragments put 37 cores' wiring pairs under
    another block, some from the Modules section to the Components one.
    Asking the replay where they go is the one answer; a second derivation
    of it here would drift from it. It costs a replay, as `apply` does.
    """
    import tempfile

    from . import _apply

    cfg = C.load(root)
    changed = []
    cmake = root / "CMakeLists.txt"
    if cmake.is_file():
        with tempfile.TemporaryDirectory(prefix="jm-settle-") as tmp:
            temp_root = Path(tmp) / C.project_name(cfg)
            _apply.replay_project(cfg, temp_root, root)
            temp_cmake = temp_root / "CMakeLists.txt"
            # gh-2906: through the one write guard, as `apply` splices it.
            if temp_cmake.is_file():
                with _apply.holding(cfg, root, [cmake]) as _h:
                    _apply._splice_cmake_components(cmake, temp_cmake, cfg)
                changed += _h.changed
    for path, order in (
        (INC.path(root, f"{C.project_name(cfg)}.h"), order_umbrella_includes),
    ):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        new = order(text, cfg)
        if new == text:
            continue
        if not C.may_write_module_file(cfg, None, root, path):
            from ._object import kept

            kept(path)
            continue
        _textio.write_text(path, new)
        changed.append(path)
    return changed


def insert_umbrella_include(root: "Path", comp: str) -> bool:
    """Add ``#include "<comp>/<comp>_core.h"`` to the umbrella header.

    One inserter for every caller, because there were three and they agreed
    only by accident. `_init.run` and `_object.run` both anchored on the
    literal ``#ifdef __cplusplus\n}\n#endif\n\n#endif`` — the umbrella's
    `extern "C"` close — while `_apply._add_umbrella_include` inserted before
    the last ``#endif``.

    gh-1148 removed that `extern "C"` block (it wrapped the component
    includes, which made this the one generated header a C++ TU could not
    include), and both string anchors stopped matching. A `str.replace` with
    no match returns the text unchanged and writes it back, so the scaffold
    reported success and silently emitted an umbrella including nothing —
    gh-975's failure mode, reproduced exactly by the change that removed the
    anchor.

    Inserting before the final ``#endif`` is what the third caller already
    did, and it depends on the include guard rather than on a block that
    turned out to be removable.

    gh-1985: and then sorted into :func:`order_umbrella_includes`, the order
    `apply` writes, read from the manifest on disk -- so the caller saves
    *comp*'s manifest entry FIRST. Appending alone listed the includes in
    the order the commands ran, which `apply` rewrote whenever that was not
    the manifest's (a split layout loads its fragments sorted).

    Returns True when the file was written.
    """
    cfg = C.load(root)
    umbrella = INC.path(root, f"{C.project_name(cfg)}.h")
    if not umbrella.exists():
        return False
    text = umbrella.read_text(encoding="utf-8")
    line = f'#include "{INC.core_include(comp, cfg)}"'
    added = add_umbrella_lines(text, [line])
    if added == text:
        return False
    new = order_umbrella_includes(added, cfg)
    _textio.write_text(umbrella, new)
    return True


def settle_umbrella(root: "Path", cfg: dict, cname: str) -> None:
    """Bring the umbrella's line for *cname* to what the saved *cfg* says,
    and report a write (gh-3133).

    For a verb that adds or removes a module's functions: the module's
    header enters the umbrella with the first and leaves with the last,
    unless an object owns the same header.
    """
    from ._apply import holding

    umbrella = INC.path(root, f"{C.project_name(cfg)}.h")
    if not umbrella.exists():
        return
    line = f'#include "{INC.core_include(cname, cfg)}"'
    text = umbrella.read_text(encoding="utf-8")
    if line in umbrella_lines(cfg):
        new = add_umbrella_lines(text, [line])
    else:
        # With the blank line that was written after it.
        new = text.replace(line + "\n\n", "", 1)
    if new == text:
        return
    new = order_umbrella_includes(new, cfg)
    with holding(cfg, root, [umbrella]) as _h:
        _textio.write_text(umbrella, new)
    if _h.changed:
        print(f"  update  {umbrella}")


def _param_headers_at_create(
    cfg: dict, component: str, init_params: "list[tuple]"
) -> "list[str]":
    """Foreign headers this component's params need, at CREATION time.

    gh-790. :func:`C.param_headers` reads the manifest, and at creation the
    component is not in it yet — ``run()`` persists it at the end. For a
    method's capsule header that never mattered, because a method is added to
    an object that already exists. An init-param arrives *with* the object,
    and its foreign type lands in the ``<comp>_create()`` prototype inside the
    sacred ``_core.h``, so missing the include leaves a header that does not
    parse until someone happens to run ``jm apply``.

    So the creation path reads the headers off the ``init_params`` argument —
    the same trick ``depends_on`` already uses two blocks above — and unions
    them with whatever the manifest does know.
    """
    out = list(C.param_headers(cfg, component))
    for p in init_params:
        h = p[11] if len(p) > 11 else ""
        if h and h not in out:
            out.append(h)
    return out


#: A generated re-export line in a package ``__init__.py``. Anchored to the
#: start of a line and required to have nothing after the imported name, so a
#: mention of the same text inside a user's docstring cannot match.
_PKG_IMPORT_RE = re.compile(r"^from \.\w+ import \w+$", re.MULTILINE)


def dll_preamble() -> str:
    """The Windows DLL-directory preamble, taken from the template that owns it.

    gh-1181. `os.add_dll_directory` is what lets an extension beside this
    ``__init__.py`` find the MinGW runtime DLLs it links against; without the
    call the import fails on Windows and nowhere else.

    Sliced out of :data:`_render.PACKAGE_INIT_PY` rather than written again
    here, because the same six lines already appear in three templates and a
    fourth copy in Python is the one that would drift silently — the templates
    at least get rendered and read. If the markers ever move, ``.index``
    raises where a copy would simply have gone stale.
    """
    tmpl = R.PACKAGE_INIT_PY
    start = tmpl.index("import os as _os")
    end = tmpl.index("del _os, _sys") + len("del _os, _sys\n")
    return tmpl[start:end]


def ensure_dll_preamble(text: str) -> str:
    """*text* with the Windows DLL-directory preamble present. Idempotent.

    gh-1181. ``jm new`` writes the MINIMAL package ``__init__.py`` — a
    docstring and nothing else — and the first standalone object then finds
    the file already there and *splices* its import into it, so the full
    template that carries the preamble was never reached. Every project built
    the ordinary way therefore had a package ``__init__.py`` with no
    ``add_dll_directory`` call, including one scaffolded with ``--windows``,
    and ``status --check`` reported it clean: ``apply`` MERGES this file, so
    the difference was never between the two sides it compares.

    Only a package that actually re-exports an extension gets the preamble —
    the guard is a ``from .X import Y`` line. An empty package has no ``.so``
    beside it to find DLLs for, and adding the block there would churn every
    project that has only module objects for no gain.

    The imports gain ``# noqa: E402`` because they now follow statements, and
    the generated file has to lint clean in a project that lints it.

    The examples build the docstring line with ``chr(34)`` because a literal
    triple quote cannot appear inside this one.

    >>> head = chr(34) * 3 + "p package." + chr(34) * 3 + chr(10)
    >>> ensure_dll_preamble(head) == head          # nothing to guard
    True
    >>> out = ensure_dll_preamble(head + "from .a import A" + chr(10))
    >>> "add_dll_directory" in out
    True
    >>> out.endswith("from .a import A  # noqa: E402" + chr(10))
    True
    >>> out.startswith(head + chr(10) + "import os")  # gh-1478
    True
    >>> ensure_dll_preamble(out) == out            # idempotent
    True
    >>> two = ensure_dll_preamble(out + "from .b import B" + chr(10))
    >>> two.endswith("from .b import B  # noqa: E402" + chr(10))
    True
    """
    if not _PKG_IMPORT_RE.search(text):
        return text
    if "add_dll_directory" not in text:
        from ._object import _leading_docstring

        # One blank line between the docstring and the preamble, whatever
        # the docstring carried: ruff format requires it (gh-1478).
        doc = _leading_docstring(text).rstrip("\n")
        doc = f"{doc}\n\n" if doc else ""
        rest = text[len(_leading_docstring(text)) :].lstrip("\n")
        text = f"{doc}{dll_preamble()}\n{rest}"
    # Annotating is a SEPARATE question from inserting: a project that already
    # had the preamble gains a second re-export the next time an object is
    # added, and that line follows statements just as much as the first one
    # did. Returning early on "preamble present" left exactly that line
    # unannotated. The pattern requires the line to END at the imported name,
    # so an already-annotated line does not match and this is idempotent.
    return _PKG_IMPORT_RE.sub(lambda m: m.group(0) + "  # noqa: E402", text)


def _splice_init_py(
    init_py: Path,
    component: str,
    Component: str,
    owned: "Iterable[str]" = (),
) -> bool:
    """Add `from .component import Component` and update __all__ in-place.

    Never removes, and never reorders the author's lines, so user edits are
    preserved. No-op if the import is already present, in either form
    (gh-2514). jm's own re-export lines -- *component*'s and those of the
    standalone objects in *owned* -- are then put in isort order (gh-2571).
    Returns whether it wrote the file.
    """
    from ._object import (
        _PLAIN_ALL_RE,
        _import_re,
        _parse_import_names,
        is_public,
        wrap_all,
    )

    text = init_py.read_text(encoding="utf-8")
    # Read in either form: gh-2514 writes a long re-export wrapped.
    # Any statement from the component, not only the first (gh-2616).
    if any(
        Component in _parse_import_names(have.group(0))
        for have in _import_re(component).finditer(text)
    ):
        return False
    import_line = f"from .{component} import {Component}\n"

    # Insert after the last relative import statement -- its last line, when
    # it is wrapped -- or at the end if there is none.
    last = None
    for last in _import_re(None).finditer(text):
        pass
    if last is not None and text.startswith("\n", last.end()):
        at = last.end() + 1
        text = text[:at] + import_line + text[at:]
    elif last is not None:  # the file ends on that statement
        text = f"{text}\n{import_line}"
    else:
        sep = "\n" if text and not text.endswith("\n") else ""
        text = text + sep + import_line

    # Append Component to __all__. An `__all__` in jm's own shape is
    # re-emitted, wrapped once it passes the column target (gh-2514); any
    # other is the author's, spliced in place (single- or multi-line). If
    # __all__ is absent entirely, append it.
    # gh-2607: a private name (`_Engine`) is imported and never listed.
    all_re = re.compile(r"(__all__\s*=\s*\[)(.*?)(\])", re.DOTALL)
    if _PLAIN_ALL_RE.search(text):
        # Re-emitted through `_fmt_all`, which leaves a private name out.
        text = wrap_all(text, [Component])
    elif not is_public(Component):
        pass
    elif all_re.search(text):

        def _splice_all(m: re.Match) -> str:
            inner = m.group(2)
            if f'"{Component}"' in inner or f"'{Component}'" in inner:
                return m.group(0)
            stripped = inner.rstrip()
            sep = ", " if stripped.rstrip(",") else ""
            return f'{m.group(1)}{stripped.rstrip(",")}{sep}"{Component}"{m.group(3)}'

        text = all_re.sub(_splice_all, text)
    else:
        text = text.rstrip("\n") + f'\n\n__all__ = ["{Component}"]\n'

    # gh-1181: this is the path a real project takes — `jm new` wrote the
    # minimal file, so the full template that carries the preamble is never
    # rendered here. Ensuring it on the splice is what makes the two ways of
    # arriving at this file agree.
    text = ensure_dll_preamble(text)
    from ._object import sort_reexports

    text = sort_reexports(text, {component, *owned})

    _textio.write_text(init_py, text)
    print(f"  update  {init_py}")
    return True


def _real_root(root: Path) -> Path:
    """The project a replay renders for, or *root* outside one."""
    from . import _object

    return _object._DOC_ROOT_OVERRIDE or root


def run(
    root: Path,
    component: str,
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
    exclusive: bool = False,
    set_state_status_errors: "list[dict] | None" = None,
    streamable: bool = False,
    async_stream: bool = False,
    stream_block_default: "int | str | dict | None" = None,
    stream_flag: "dict | None" = None,
    stream_hooks: bool = True,
    stream_doc: str = "",
    impl_body: str | None = None,
    create_impl_body: str | None = None,
    reset_impl_body: str | None = None,
    destroy_impl_body: str | None = None,
    init_params: list[tuple[str, str, str]] = (),
    # gh-2401: the manifest's `init_post_parse`, manifest-only, so only
    # `jm apply`'s replay passes it (`_apply._object_kwargs`). Persisted
    # into the replay's manifest, not rendered: the binding `apply` writes
    # is `_glue.component_ctx`'s, re-rendered after the replay.
    init_post_parse_impl: str = "",
    opaque_fields: list[tuple[str, str]] = (),
    opaque_state: bool = False,
    header_only: bool = False,
    core_family: "C.CoreFamily | None" = None,
    no_ctor_names: "frozenset[str]" = frozenset(),
    controllable_names: "frozenset[str]" = frozenset(),
    state_str_hints: "dict[str, str] | None" = None,
    state_docs: "dict[str, str] | None" = None,  # gh-2401, manifest-only
    pytest_: bool | None = None,
    pytest_benchmark_: bool | None = None,
    class_name: str | None = None,
    depends_on: list[str] = (),
    extra_link_libs: list[str] = (),
    extra_include_dirs: list[str] = (),
    create_fn: str | None = None,
    create_why: bool = False,  # gh-2552: see `_object.run`
    create_nogil: bool = False,  # gh-3204: the same
    create_errno: bool = False,  # gh-3208: the same
    create_filename: str = "",
    destroy: "dict | None" = None,
    # gh-1172: manifest-only (no `jm object --doc`), forwarded by
    # `_object.run` so `jm apply`'s replay re-persists it. The peer save in
    # `_object.py` is the module-object path.
    doc: str = "",
    # gh-856: `jm apply` replays into a HALF-BUILT temp tree — the object
    # is created before its methods are replayed, so the temp manifest
    # legitimately has none yet. `exit` names one of those methods, so it
    # cannot be resolved from the temp cfg; the replay passes the SOURCE
    # manifest's list here. None means "read it from cfg", which is right
    # for every non-replay caller.
    _hint: bool = True,
    declared_methods: "list[dict] | None" = None,
    # gh-1997: the object's `[[<obj>.extra_methods]]` rows. Manifest-only, so
    # only `jm apply`'s replay passes them (`_apply._object_kwargs`), for the
    # reason it passes `destroy`: the binding rendered here is the replay's
    # final one for an object with no other members.
    extra_methods: "list[dict] | None" = None,
    # gh-1882, gh-2959: the manifest's own `reset_impl` / `create_impl`
    # keys (and their `_file`), as written, so every later render reads whose
    # body each is. The replay passes them, and `jm object --impl create::`
    # / `reset::` passes the body it lifted (gh-2991).
    impl_decl: "dict[str, str] | None" = None,
) -> None:
    C.require_name(component, "component")
    # gh-910: every OTHER name this object declares, checked here because the
    # manifest section is composed at the very end of this function (the
    # `add_component` call) while the sacred header is written two hundred
    # lines earlier. `C.save`'s gate catches all of these, but by then
    # `native/inc/<comp>/<comp>_core.h` already contains `double gaïn;` and
    # the command has left a half-made tree behind — which is the recovery
    # cost gh-625 was filed about, reached by a different route.
    #
    # The payload list is enumerated because these arrive as parameters and
    # there is nothing to derive it from; the walk inside still derives the
    # names within each. A payload kind added later and forgotten here is
    # refused by `save` exactly as it is today, not let through.
    C.require_declared_names(
        {
            component: {
                "state": C.as_named_tables(state_vars),
                "init_params": C.as_named_tables(init_params),
                "array_args": C.as_named_tables(array_args),
                "opaque_fields": C.as_named_tables(opaque_fields),
                "methods": C.as_named_tables(declared_methods),
                "destroy": destroy or {},
                **({"class_name": class_name} if class_name else {}),
            }
        }
    )
    # gh-1512: `tp_init` parses init params beside its own C signature, so
    # they are held to the same names as a method's params.
    require_param_names(f"object '{component}'", init_params)

    cfg_path = root / C.FILENAME
    if not cfg_path.exists():
        print(
            f"error: no {C.FILENAME} found in {root}.\nRun 'just-makeit new' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    cfg = C.load(root)
    if component in C.components(cfg):
        print(
            f"error: component '{component}' already exists in this project.",
            file=sys.stderr,
        )
        sys.exit(1)
    # gh-1489: render from the resolved types, persist the declared ones --
    # see `C.resolve_init_param_tuples`.
    declared_init_params = list(init_params)
    init_params = C.resolve_init_param_tuples(cfg, init_params)

    # Inject the starter "gain" field only when the CLI got no --state
    # (state_vars is None) and the struct isn't opaque-managed. An explicit
    # [] — e.g. apply replaying an object whose last field was removed —
    # stays empty rather than resurrecting `gain`.
    # gh-2215: `opaque_state` too -- a starter field in a struct the header
    # does not publish is a member nobody declared, and `jm script` replays
    # the manifest's `state = []` with no `--state` at all.
    _has_opaque = bool(opaque_fields) or opaque_state
    if no_state:
        vars_ = []
    elif state_vars is None:
        vars_ = [] if _has_opaque else [("gain", "float", "0.0f")]
    else:
        vars_ = list(state_vars)
    pkg = C.project_name(cfg)
    version = C.project_version(cfg)
    if perf is None:
        perf = C.is_perf(cfg)
    if pytest_ is not None:
        cfg.setdefault("project", {})["pytest"] = (
            "true" if pytest_ else "false"
        )
    if pytest_benchmark_ is not None:
        cfg.setdefault("project", {})["pytest_benchmark"] = (
            "true" if pytest_benchmark_ else "false"
        )

    ctx = _make_component_ctx(component, cfg)
    if class_name is not None:
        ctx["Component"] = class_name
        # gh-915: the seed built `tp_doc` from the derived name before the
        # override was known, so `--class-name DDC` produced a class whose
        # own runtime docstring called it a "Ddc". Usually invisible —
        # `_glue.component_ctx` replaces this from create()'s @brief once the
        # header has one — which is exactly why it survived: it is wrong only
        # on the objects nobody has documented yet.
        ctx["tp_doc"] = (
            f'"{class_name} component. Wraps {ctx["csym"]}_state_t."'
        )
    ctx.update(
        {
            "package": pkg,
            "PACKAGE": pkg.upper(),
            "project": pkg.replace("_", "-"),
            "project_underscore": pkg,
            "version": version,
            **INC.ctx_slots(cfg),
        }
    )

    sample_ctx = Ctx.make_sample_ctx(
        arg_type, return_type, C.project_bench_block_sizes(cfg)
    )
    ctx.update(sample_ctx)

    # gh-2959: whose create() body it is, as the manifest says.
    _authors_create = bool(
        Ctx.declared_create_impl({component: impl_decl or {}}, component)
    )
    ctx.update(
        Ctx.make_state_ctx(
            ctx["component"],
            ctx["Component"],
            vars_,
            array_args=array_args,
            no_state=no_state,
            init_params=init_params,
            opaque_fields=opaque_fields,
            no_ctor_names=no_ctor_names,
            create_fn=create_fn,
            create_why=create_why,  # gh-2552
            no_reset=no_reset,
            opaque_state=opaque_state,
            header_only=header_only,
            csym=ctx["csym"],
            # gh-1761: an array state field's `set_<name>` str_hint. The
            # argument, not the manifest: at creation (and in a replay) the
            # component is not in `cfg` until `add_component` below.
            str_hints=state_str_hints,
            # gh-1882: the argument too, for the same reason.
            reset_impl=reset_impl_body is not None,
            create_impl=_authors_create,  # gh-2959
        )
    )
    ctx.update(Ctx.make_perf_ctx(perf))
    # gh-92: route through the canonical resolver so this matches the
    # default already applied inside make_sample_ctx. Inline string
    # defaults here used to disagree on the void-arg case, causing the
    # bench to be rendered against a (non-void) sample_ctx return type
    # while step_ctx received "void" — the resulting bench would assign
    # the void step() return into a typed _sink, failing the build.
    _rt = Ctx.resolve_return_type(arg_type, return_type)
    ctx.update(
        Ctx.make_step_ctx(
            ctx,
            arg_type,
            _rt,
            no_step=no_step,
            mutable=mutable,
            delegate=step_delegates,
            controllable=[
                (n, ct) for n, ct, _ in vars_ if n in controllable_names
            ],
        )
    )
    ctx.update(
        Ctx.make_methods_ctx(
            ctx["component"],
            ctx["Component"],
            [],
            pkg=pkg,
            py_create_args=ctx.get("py_create_args", ""),
            no_state=no_state,
            serializable=serializable,
            csym=ctx["csym"],
            extra_methods=extra_methods,  # gh-1997
            set_state_status_errors=set_state_status_errors,  # gh-2470
            # gh-3073: a new object declares no method yet, so there is no
            # GIL-free call to refuse.
            exclusive=False,
            no_reset=no_reset,
        )
    )
    # gh-1509: the C triplet that binding calls, declared in the sacred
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
    # No properties exist at creation time (jm property adds them later) —
    # still call this so property_stubs_pyi resolves to "" rather than
    # leaving <<property_stubs_pyi>> unrendered in the fresh .pyi (gh-446).
    ctx.update(
        Ctx.make_properties_ctx(
            ctx["component"],
            ctx["Component"],
            [],
            csym=ctx["csym"],
        )
    )
    # Same reasoning as properties above (gh-481): a fresh object declares no
    # warnings, but the slot must still resolve or the new _ext.c ships with a
    # literal <<init_warn_block>> in it.
    ctx.update(Ctx.make_warnings_ctx(ctx["component"], ctx["Component"], []))
    # gh-482: likewise undeclared at creation, which yields the historical
    # MemoryError block — so this render stays byte-identical to before.
    ctx.update(
        Ctx.make_errors_ctx(
            ctx["component"], create_fn=create_fn, csym=ctx["csym"]
        )
    )
    # gh-541/gh-544: the destructor contract. Re-run here with the settled
    # ComponentW and the caller's spec, which `jm apply` supplies when
    # replaying a manifest that declares [<comp>.destroy]. This is the render
    # that also stamps the SACRED _core.h/_core.c signature, so a fresh
    # scaffold of a fallible destructor gets `int <comp>_destroy(...)` and a
    # `return 0;` stub without any hand edit.
    _methods_now = (
        declared_methods
        if declared_methods is not None
        else C.methods(cfg, component)
    )
    ctx.update(
        # gh-856: the replay path this comment already described. C.methods
        # is right for BOTH creation (component absent -> []) and replay.
        Ctx.make_destroy_ctx(
            ctx["component"],
            ctx["ComponentW"],
            destroy,
            _methods_now,
            class_name=class_name or "",
            # gh-1326: the standalone creation path dropped it too.
            create_fn=create_fn or "",
            csym=ctx["csym"],
            # gh-2187: from the state this render holds, as in _object.
            lends=_borrow.lends_from(
                _methods_now, C.properties(cfg, component), vars_
            ),
            properties=C.properties(cfg, component),
        )
    )
    _inflight.name_gone(ctx, (destroy or {}).get("name") or "destroy")
    # Stream generator (gh-201). At creation there are no extra methods yet, so
    # a streamable object resolves its producer to the built-in source `steps`;
    # a later variable_output method re-points it (recomputed on every render).
    ctx.update(
        Ctx.make_stream_ctx(
            ctx["component"],
            ctx["Component"],
            ctx["ComponentW"],
            streamable=streamable,
            async_stream=async_stream,
            methods=[],
            arg_type=arg_type,
            return_type=_rt,
            default_block=stream_block_default,
            flag=stream_flag,
            hooks=stream_hooks,
            doc=stream_doc,
        )
    )
    # No module argument: `_init.run` is the standalone-object path (see the
    # note on `doc` above); `_object.py` renders module objects and passes
    # the module id there. The helper is still used so the spelling is
    # shared rather than re-typed (gh-1208).
    import_line = class_import_line(pkg, ctx["Component"])
    # Class docstring via the one shared builder (same as the module .pyi path),
    # so the summary/Parameters can never drift between the two generators. The
    # scaffold/create path has only jm's own boilerplate Doxygen in the header,
    # so doc_blocks=None yields the generic "<Component> component." — a header
    # enriched later re-derives on the next `jm bind`/mutation (the _glue path).
    from . import _stubs as _S

    ctx["class_docstring"] = _S.class_docstring_block(
        component,
        ctx["Component"],
        vars_ or [],
        no_state,
        init_params,
        import_line,
        ctx.get("py_create_args", ""),
        doc_blocks=None,
        custom_reset=Ctx.reset_is_authors(
            reset_impl=reset_impl_body is not None,
            init_params=init_params,
            no_reset=no_reset,
        ),
        csym=ctx["csym"],
        readback_vars=[] if _authors_create else vars_ or [],
        ctor_names=ctx["ctor_names"],
        array_args=array_args,
    )

    if create_impl_body is not None:
        from ._object import _indent_body

        ctx["create_assignments"] = _indent_body(create_impl_body)
    # gh-542: with no_reset there is no <comp>_reset() to hold a body, so a
    # lifted reset impl would be spliced into the file bare. Drop it.
    if reset_impl_body is not None and not no_reset:
        from ._object import _indent_body

        ctx["reset_assignments"] = _indent_body(reset_impl_body)
    if destroy_impl_body is not None:
        from ._object import _indent_body

        ctx["destroy_impl"] = _indent_body(destroy_impl_body) + "\n"

    # gh-225: a `depends_on = [{name="dep", link=true}]` entry adds the
    # dependency's `<dep>_core` directly to the consuming target's link line
    # (the same slot extra_link_libs feeds), so its symbols resolve in the
    # built .so. These go on the .so link only — NOT PUBLIC on <comp>_core,
    # because CMake won't propagate the objects transitively into the .so
    # (gh-160). The header-only behaviour of a bare-string dep is unchanged.
    # Read from the depends_on param, not cfg: this component is not yet in
    # the loaded manifest at render time (it's persisted at the end of run()).
    # gh-280: flatten the depends_on closure so the consuming target links every
    # core it transitively pulls in (a CMake OBJECT lib won't propagate them).
    # gh-2955: *extra_link_libs* is the raw list; a `test_only` row is
    # not shipped.
    shipped_libs = C.dep_names(C.shipped_deps(extra_link_libs))
    block_libs = shipped_libs + C.transitive_dep_cores(
        cfg, depends_on, link_only=True
    )
    extra_link_libs_block = (
        "\n    ".join(block_libs) + "\n    " if block_libs else ""
    )
    ctx["extra_link_libs_block"] = extra_link_libs_block
    # gh-2320: the C test and bench link what the .so does, plus what a
    # `test_only` edge reaches (gh-537) -- the one thing they need that the
    # .so must not have. They shared the .so's block, which `dep_link_libs`
    # filters test_only out of, so a standalone object's test-only sibling
    # reached neither. Its own edges are walked as the .so walks a link=true
    # one. gh-2955: and the `test_only` extra libraries, which the core's
    # PUBLIC line does not carry to them.
    test_libs = list(block_libs)
    for core in C.test_only_libs(extra_link_libs) + C.transitive_dep_cores(
        cfg,
        [
            {"name": n, "link": True}
            for n in C.dep_names(C.test_only_deps(depends_on))
        ],
        link_only=True,
    ):
        if core not in test_libs:
            test_libs.append(core)
    ctx["test_link_libs_block"] = (
        "\n    ".join(test_libs) + "\n    " if test_libs else ""
    )
    ctx["extra_ext_sources"] = ""  # populated on jm method --varargs
    # extra_include_dirs is a list of CMake include dirs (literals or ${VAR}
    # references). Each dir lands on its own indented line inside the
    # target_include_directories(...) blocks; leading "\n    " puts the first
    # entry on a new line so the closing ')' stays clean.
    extra_include_dirs_block = (
        "\n    " + "\n    ".join(extra_include_dirs)
        if extra_include_dirs
        else ""
    )
    ctx["extra_include_dirs_block"] = extra_include_dirs_block
    # gh-170: a `depends_on` component is linked AND its header is included, so
    # opaque fields of the dependency's types (e.g. `lfsr_state_t *`) compile
    # without a manual edit. Only deps with a real header are included (a bare
    # link target like `lo_core` is skipped). Each include is newline-prefixed
    # so it sits cleanly after the (possibly empty) perf include.
    # gh-432: method params' `header` keys (a capsule param's foreign type)
    # are included the same way when the header exists.
    ctx["depends_includes"] = "".join(
        "\n" + line
        for _inc, line in _core_h_includes(
            root,
            depends_on,
            _param_headers_at_create(cfg, ctx["component"], init_params),
        )
    )

    # gh-994: a declared method may replace a built-in outright — a
    # `reset(start)`, or a `steps` promoted to a variable-output method. Blank
    # the built-in's slots so the method's stub is the only definition of the
    # symbol; leaving them filled put two definitions of `<comp>_reset` in a
    # create-only `_core.c` and the tree jm had just written did not compile.
    # gh-131 already blanked four of `reset`'s five; the `_core.c` body was
    # the one nothing suppressed.
    for _slot in overridden_builtin_slots(
        ctx["component"],
        C.resolved_methods(cfg, component, list(declared_methods or [])),
        ctx,
    ):
        ctx[_slot] = ""

    def r(tmpl):
        return R.render(tmpl, ctx)

    comp = ctx["component"]

    # gh-1117: the real rendezvous, set HERE rather than in each caller's ctx
    # assembly. This function is the one place every component render path
    # passes through -- the five COMPONENT_EXT_C call sites each build their
    # own context, and setting it in `_glue.component_ctx` alone made every
    # unit test pass while `jm apply` on a real project emitted nothing at
    # all, because the replay does not go through `_glue`. Measured on a
    # scaffolded project, which is the only thing that could have caught it.
    #
    # A standalone object's own `.so` IS its extension module, so the module
    # id is the component name. An object inside a module contributes a
    # fragment with no `PyInit_`; its aggregator carries the block instead.
    ctx["procglobal"] = _procglobal.rendezvous_c(cfg, comp)

    # extra_link_on_core: propagates external includes to the OBJECT library
    # so that its header files can #include external library headers directly.
    # gh-1432: through the shared emitter, so the keyword follows the
    # library KIND. A header-only core is an INTERFACE library and
    # `PUBLIC` is not merely wrong there -- CMake refuses the target.
    ctx["extra_link_on_core"] = R.core_link_c(
        comp, shipped_libs, header_only, include=False
    ) + combined_link_c(
        shipped_libs,
        header_only,
        # gh-1613: the REAL tree's object libraries. `apply` renders into a
        # temp replay tree that has no hand-written c_deps directory in it;
        # the replay names the real one, as it does for gh-1046's targets.
        frozenset(declared_cores(_real_root(root))),
    )
    # extra_include_dirs_on_core: PUBLIC include dirs on the OBJECT library so
    # downstream consumers (Python ext, test, bench) inherit them transitively.
    ctx["extra_include_dirs_on_core"] = R.core_link_c(
        comp, list(extra_include_dirs or []), header_only, include=True
    )

    # gh-1311: the core library's KIND. A header-only component has no
    # `_core.c`, and an OBJECT library with no sources fails configure --
    # so it declares an INTERFACE library carrying the include dirs.
    ctx["component_core_decl"] = R.component_core_decl(comp, header_only)

    # gh-1311: the full context is assembled by here -- state, step,
    # methods, properties -- which is the only point at which every
    # declaration slot the header carries actually exists. Moving the
    # core inline earlier left `steps()` declared and undefined.
    Ctx.apply_header_only(ctx, header_only, core_family)

    print(f"just-makeit: adding component '{comp}' to project '{pkg}'")
    print()

    if perf and not C.is_perf(cfg):
        cfg.setdefault("project", {})["perf"] = "true"

    if perf:
        perf_h = INC.path(root, "jm_perf.h")
        if not perf_h.exists():
            _write(perf_h, r(R.JM_PERF_H))
        simd_h = INC.path(root, "jm_simd.h")
        if not simd_h.exists():
            _write(simd_h, R.JM_SIMD_H)

    core_h_tmpl = R.COMPONENT_CORE_H
    core_c_tmpl = R.COMPONENT_CORE_C
    ext_c_tmpl = R.COMPONENT_EXT_C
    # gh-1216: pick up a hand-written `<comp>_ext_extra.c` that is already on
    # disk. At object-creation time there can be no such file and this is `""`,
    # so a fresh scaffold renders byte-identically. It matters when this path
    # re-materializes a component whose hook survived -- `jm regenerate` now
    # keeps the hook, and rebuilding the binding without the include would
    # leave the file present, preserved, and still compiling into nothing,
    # which is the same silence gh-1202 reports.
    ctx["extra_include"] = standalone_extra_include(
        root, comp, extra_methods or ()
    )
    bench_c_tmpl = R.NO_STEP_BENCH_C if no_step else R.COMPONENT_BENCH_C
    pytest_tmpl = R.PYTEST_TEST_PURE if C.is_pytest(cfg) else R.PYTEST_TEST
    bench_py_tmpl = (
        R.COMPONENT_BENCH_PYTEST_BM
        if C.is_pytest_benchmark(cfg)
        else R.COMPONENT_BENCH_PY
    )
    ctx["class_import"] = R.class_import(pkg, ctx["Component"])
    ctx["bench_run"] = R.bench_run(
        f"src/{pkg}/{C.PY_BENCH_DIR}/bench_{comp}.py",
        C.is_pytest_benchmark(cfg),
    )
    init_py_tmpl = R.PACKAGE_INIT_PY

    # C headers. Object creation is create-only (the verb errors on a
    # duplicate name), so the sacred files are written fresh — never spliced.
    # gh-2459: only into a directory jm can show is its own.
    INC.refuse_occupied(root, cfg, comp)
    core_h_path = INC.core_h(root, comp, cfg)
    _write(
        core_h_path,
        r(core_h_tmpl),
        "update" if core_h_path.exists() else "create",
    )
    if impl_body is not None and not no_step:
        from . import _impl as I

        h_path = INC.core_h(root, comp, cfg)
        h_text = h_path.read_text(encoding="utf-8")
        h_text = I.patch_function_body(
            h_text, f"{CSYM.stem(root, comp)}_step", impl_body
        )
        _textio.write_text(h_path, h_text)

    # C sources (create-only — see above).
    #
    # gh-1311: a header-only component has NO `_core.c`. Its whole
    # implementation is `static inline` in the sacred header, so there is
    # nothing out-of-line to scaffold -- and writing an empty one would be
    # worse than not writing it, because the CMake core library is INTERFACE
    # and would not compile it, leaving a file that looks authoritative and
    # reaches no build.
    if not header_only:
        core_c_path = INC.src_path(root, comp, cfg) / f"{comp}_core.c"
        _write(
            core_c_path,
            r(core_c_tmpl),
            "update" if core_c_path.exists() else "create",
        )
    _write(INC.src_path(root, comp, cfg) / f"{comp}_ext.c", r(ext_c_tmpl))

    # gh-1117: the process-global contract header, when the component declares
    # `process_global`. Generated (never hand-edited), unlike the sacred
    # `_core.h` above -- the two accessors it declares are jm's to name and
    # the author's to implement.
    #
    # gh-1140: this comment used to say the file was "rewritten on every
    # apply", and that `_apply`'s glue list was gated on the same call. Both
    # halves were false -- `apply` had no such entry, so the file was written
    # here once and never maintained, and gh-1134's fix reached the generated
    # bindings while the copy of that same import path in this header stayed
    # stale. `_apply._reconcile_procglobal_headers` is what makes it true.
    _pg_h = _procglobal.render_header(cfg, comp, process_global)
    if _pg_h:
        _write(INC.path(root, _procglobal.header_name(comp, cfg)), _pg_h)

    build = C.build_system(cfg)

    if build == "cmake":
        _write(
            INC.src_path(root, comp, cfg) / "CMakeLists.txt",
            R.with_extra_cmake(r(R.CMAKE_LISTS_COMPONENT), comp),
        )

    # C test
    # gh-806: via the one renderer that stamps the scaffold check count.
    _write(
        INC.native_path(root, "test", comp, cfg),
        R.render_component_test_c(ctx),
    )
    # gh-1361: the link-check table the C test build names. Written here so
    # the build files never name a source that does not exist; the binding
    # writers refresh it once the calls are known.
    from . import _linkcheck

    _linkcheck.write_held(root, cfg, comp)
    # gh-934: the shared assertion harness, written once per project like
    # jm_bench.h beside the benchmarks. Create-only -- `apply` never rewrites
    # it, so a project may extend it.
    jm_test_h = root / INC.harness_rel(INC.TESTS_DIR)
    if not jm_test_h.exists():
        # Rendered: its #include of clib_common.h is spelled by the layout.
        _write(jm_test_h, r(R.JM_TEST_H))

    # C benchmark
    _write(INC.native_path(root, "bench", comp, cfg), r(bench_c_tmpl))
    jm_bench_h = root / INC.harness_rel(INC.BENCH_DIR)
    if not jm_bench_h.exists():
        _write(jm_bench_h, R.JM_BENCH_H)

    # Python package — create __init__.py on first component; splice on subsequent ones
    init_py = root / "src" / pkg / "__init__.py"
    if not init_py.exists():
        from ._object import sort_reexports, wrap_all

        # In jm's form from the first write: a long name wraps (gh-2514).
        _write(init_py, wrap_all(sort_reexports(r(init_py_tmpl), {comp})))
    else:
        # gh-2906: through the one write guard, as `apply` merges it.
        from ._apply import holding

        with holding(cfg, root, [init_py]):
            _splice_init_py(
                init_py,
                comp,
                ctx["Component"],
                [c for c in C.components(cfg) if not C.module_of(cfg, c)],
            )

    _write(root / "src" / pkg / f"{comp}.pyi", R.render_component_pyi(ctx))
    _write_held(
        cfg, root, root / "src" / pkg / C.PY_TESTS_DIR / "__init__.py",
        R.TESTS_INIT_PY,
    )  # fmt: skip
    # gh-1489: born owned -- `apply` keeps it in step with the constructor
    # until the author deletes the token and takes it over.
    _write(
        root / "src" / pkg / C.PY_TESTS_DIR / f"test_{comp}.py",
        R.owned_scaffold(
            R.render_scaffold_py(pytest_tmpl, ctx), f"test_{comp}.py"
        ),
    )

    # Python benchmark
    benchmarks_init = root / "src" / pkg / C.PY_BENCH_DIR / "__init__.py"
    if not benchmarks_init.exists():
        _write(benchmarks_init, "")
    # gh-1528: born owned too -- it constructs the object, so it goes stale
    # with the constructor exactly as the test did. gh-2316: unless the
    # object declines it, and then the replay renders none to restore.
    if not no_python_bench:
        _write(
            root / "src" / pkg / C.PY_BENCH_DIR / f"bench_{comp}.py",
            R.owned_scaffold(
                R.render_scaffold_py(bench_py_tmpl, ctx), f"bench_{comp}.py"
            ),
        )

    # Benchmark history dir — dated snapshots committed to git
    gitkeep = root / "benchmarks" / "history" / ".gitkeep"
    if not gitkeep.exists():
        _write(gitkeep, "")

    if build == "cmake":
        # Write cmake/pkg.pc.in if the project predates v0.4
        pc_in = root / "cmake" / f"{pkg}.pc.in"
        if not pc_in.exists():
            _write(
                pc_in,
                R.owned_packaging(R.render(R.CMAKE_PC_IN, ctx), pc_in.name),
            )

        # The umbrella header. Its include line, and the root CMakeLists
        # wiring, are written after the manifest is saved below (gh-1985).
        umbrella = INC.path(root, f"{pkg}.h")
        if not umbrella.exists():
            _write(umbrella, R.render(R.UMBRELLA_H, ctx))
    else:
        # Patch TARGETS and C_TESTS lists, insert compile rules into Makefile
        mf_path = root / "Makefile"
        mf = mf_path.read_text(encoding="utf-8")
        target = f"src/{pkg}/{comp}$(EXT)"
        ctest = f"test_{comp}_core"
        mf = re.sub(r"^(TARGETS\s*:=.*)$", rf"\1 {target}", mf, flags=re.M)
        mf = re.sub(r"^(C_TESTS\s*:=.*)$", rf"\1 {ctest}", mf, flags=re.M)
        # gh-832: the bench source has always been written; nothing built it.
        # A project scaffolded before this has no `C_BENCHES :=` line, so the
        # substitution is a no-op there rather than an error — and
        # `_hollow.orphans` keys off whether the tree builds any bench at all,
        # so such a project is not reported for a category it cannot build.
        mf = re.sub(
            r"^(C_BENCHES\s*:=.*)$", rf"\1 bench_{comp}_core", mf, flags=re.M
        )
        rules = R.render(R.MAKEFILE_SIMPLE_COMPONENT, ctx)
        mf = mf.replace("# ── Fixed targets", rules + "# ── Fixed targets")
        _write_held(cfg, root, mf_path, mf, "update")

    # just-makeit.toml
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
        header_only_=header_only,
        core_family_=core_family,
        mutable_=mutable,
        step_delegates_=step_delegates,
        serializable_=serializable,
        exclusive_=exclusive,
        create_nogil_=create_nogil,
        create_errno_=create_errno,
        create_filename_=create_filename,
        set_state_status_errors_=set_state_status_errors,
        streamable_=streamable,
        async_stream_=async_stream,
        stream_block_default_=stream_block_default,
        stream_flag_=stream_flag,
        stream_hooks_=stream_hooks,
        stream_doc_=stream_doc,
        init_params_=declared_init_params,
        class_name_=class_name,
        create_fn_=create_fn,
        depends_on_=list(depends_on),
        # gh-1066: both of these were RENDERED from (see the make_state_ctx
        # call above) and then not persisted, so a standalone object's
        # `no_ctor` / `opaque` existed in the generated C and nowhere in the
        # manifest. Everything downstream that rebuilds from the manifest --
        # `jm apply`'s replay above all -- therefore rebuilt the object
        # WITHOUT them, and the sacred header (rendered once, from the
        # arguments) kept the narrowed `create()` while the regenerated
        # binding went back to the full one. Two files jm owns, disagreeing,
        # on a project that then does not compile.
        #
        # The peer save in `_object.py` passes both. This one passed
        # `controllable_names_` and stopped one line short of the other two,
        # which is why `controllable` survived a round-trip and these did not.
        opaque_fields_=list(opaque_fields),
        no_ctor_names_=no_ctor_names,
        controllable_names_=controllable_names,
        state_str_hints_=state_str_hints,
        state_docs_=state_docs,
        extra_link_libs_=list(extra_link_libs),
        extra_include_dirs_=list(extra_include_dirs),
        doc_=doc,
        # gh-2401: persisted, as gh-1971 does on the module path, so every
        # later render of the replay's scratch manifest has it.
        init_post_parse_=init_post_parse_impl,
    )
    # gh-541/gh-544: persist the destructor contract so it survives the
    # manifest round-trip. `jm apply` replays through this path, and a key
    # apply silently drops is the second defect gh-519 shipped.
    C.set_destroy_spec(cfg, comp, destroy or {})
    # gh-1997: and the extra-method rows, for the same reason.
    C.set_extra_methods(cfg, comp, extra_methods or [])
    # gh-1882: and the declared reset body, which every later render reads
    # through `Ctx.manifest_reset_is_authors`.
    cfg[comp].update(impl_decl or {})
    C.save(root, cfg)
    print(f"  update  {cfg_path}")

    if build == "cmake":
        # gh-1985: AFTER the save. Both writers place *comp* where `apply`
        # does, by the order of the manifest on disk, and until it is saved
        # that manifest has no *comp* to place -- the include went to the
        # bottom and the block to the top, so a split layout (fragments load
        # sorted) got the order the commands ran in, which `apply` rewrote.
        from ._apply import holding

        with holding(cfg, root, [umbrella]) as _h:
            insert_umbrella_include(root, comp)
        if _h.changed:
            print(f"  update  {umbrella}")
        # The add_subdirectory + target_sources, in the `# ── Components`
        # section -- the same writer `_object.run` uses, so a project built
        # via `jm new --object` and one built via `jm new` + `jm object` have
        # identical CMakeLists, and `jm apply`'s aggregate reconcile is a
        # no-op on either.
        # gh-1311: a header-only core is an INTERFACE library, which has no
        # objects to fold into lib<pkg>. Wiring one in is a CONFIGURE error
        # -- `$<TARGET_OBJECTS:>` is resolved then -- so the project would
        # not build at all. `_libwiring`'s detector already reaches the same
        # answer from the tree (it matches `add_library(... OBJECT`); this is
        # the creation-time half, which emits rather than detects.
        with holding(cfg, root, [root / "CMakeLists.txt"]):
            splice_cmake_component(
                root,
                pkg,
                comp,
                dep_core_libs(depends_on)
                + ([] if header_only else [f"{comp}_core"]),
                owner=cfg,
            )

    print()
    if _hint:
        print(
            "Done!  "
            + _msvc.next_steps("make && make test", _msvc.test_steps(root))
        )
