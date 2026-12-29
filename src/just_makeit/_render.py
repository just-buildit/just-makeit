"""
_render.py — template loading and rendering for just-makeit.

Templates live in src/just_makeit/templates/ as real files. This module
loads them at import time and exposes them as module-level constants with
the same names callers already use (COMPONENT_CORE_H, CMAKE_LISTS_TOP, etc.).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from ._types import (
    c_param_list,
    _CTYPE_META,
    _CTYPE_TO_NPY,
    record_tuple_build,
    _join_fmt_with_optional,
    array_elem_ctype,
    is_array_param_type,
    parse_out_type,
    param_writable,
    param_scalar_out,
    fn_input_params,
    zero_return,
)
from . import _coerce
from . import _config as C
from ._keys import truthy
from . import _enumc
from . import _record
from . import _borrow
from . import _outbuf
from . import _incpath as INC
from . import _csym as CSYM
from ._report import Refusal
from ._context._diagnostics import (
    WHY_C_ARG,
    WHY_C_PARAM,
    WHY_DECL,
    reason_raise_c,
    WHY_LOCAL,
)
from ._keys import is_set

_TMPL_DIR = Path(__file__).parent / "templates"


class PyTemplate(str):
    """A Python template whose module docstring carries slots.

    The docstring is cut out at load time into :attr:`doc`, and the
    template text holds the slot ``<<jm_module_doc>>`` in its place.
    :func:`render` renders :attr:`doc` with the same context and writes it
    through `_docstring.docstring_literal`, so a slot's value -- a project
    name, a path -- reads back as written, quote or backslash included,
    instead of being pasted between quotes it could close.
    """

    doc: str


#: The first triple-quoted string in a Python template: its module docstring.
_PY_DOC_RE = re.compile(r"\"\"\"(.*?)\"\"\"", re.DOTALL)


def _load(relpath: str) -> str:
    """The template at *relpath*; a :class:`PyTemplate` when it is Python
    and its module docstring carries a slot."""
    text = (_TMPL_DIR / relpath).read_text(encoding="utf-8")
    m = _PY_DOC_RE.search(text) if relpath.endswith((".py", ".pyi")) else None
    if m is None or "<<" not in m.group(1):
        return text
    tmpl = PyTemplate(
        text[: m.start()] + "<<jm_module_doc>>" + text[m.end() :]
    )
    tmpl.doc = m.group(1)
    return tmpl


# ── C headers ────────────────────────────────────────────────────────────────
CLIB_COMMON_H = _load("c/inc/clib_common.h")
PYEX_COMMON_H = _load("c/inc/pyex_common.h")
JM_SIMD_H = _load("c/inc/jm_simd.h")
JM_PERF_H = _load("c/inc/jm_perf.h")
JM_BENCH_H = _load("c/inc/jm_bench.h")
JM_TEST_H = _load("c/inc/jm_test.h")
COMPONENT_CORE_H = _load("c/inc/component_core.h")
MODULE_CORE_H = _load("c/inc/module_core.h")
UMBRELLA_H = _load("c/inc/umbrella.h")
# Seeded into a new project only when `--c-style clang-format` is requested
# (gh-265), so `clang-format --style=file` has the house style to format to.
CLANG_FORMAT = _load("c/.clang-format")
# ── C source ─────────────────────────────────────────────────────────────────
COMPONENT_CORE_C = _load("c/src/component_core.c")


def _splice(template: str, token: str, text: str) -> str:
    """Replace the one ``/*<<token>>*/`` line in *template* with *text*.

    Used only at import, to build one template out of another. Exactly one
    match is required: a missing token would ship the composed file without
    the spliced part, and a doubled one would ship it twice, and either one
    renders and compiles without complaint.
    """
    marker = f"/*<<{token}>>*/\n"
    if template.count(marker) != 1:
        raise AssertionError(
            f"_splice: expected exactly one {marker!r} line in the template"
        )
    return template.replace(marker, text)


# The per-object type section (struct, lifecycle, PyMethodDef, PyTypeObject)
# is ONE file that every object's binding reads. A standalone object's
# `_ext.c` splices it in here, and a module object's section and fragment
# render it through `render_type_section`. Two copies of it drifted (gh-1860).
#
# The two shapes differ only in where the object's `_core.h` include goes:
# a standalone `_ext.c` includes it in the file head, before
# `jm_array_arg_c`, and a module includes each object's header just after
# that object's banner. The section carries a `<<type_core_include>>` slot
# for it, which the standalone composition empties here and
# `render_type_section` fills.
COMPONENT_TYPE_SECTION = _load("c/src/component_type.c")
COMPONENT_EXT_C = _splice(
    _load("c/src/component_ext.c"),
    "component_type_section",
    COMPONENT_TYPE_SECTION.replace("/*<<type_core_include>>*/", ""),
)
COMPONENT_TEST_C = _load("c/src/component_test.c")
COMPONENT_BENCH_C = _load("c/src/component_bench.c")
NO_STEP_BENCH_C = _load("c/src/no_step_bench.c")
MODULE_CORE_C = _load("c/src/module_core.c")
LIB_STUB_C = _load("c/src/lib_stub.c")
# ── CMake ────────────────────────────────────────────────────────────────────
# gh-1305: the one declaration of `JM_MATH_LIBRARY`, prepended to every
# generated CMakeLists that links libm. It is a preamble rather than a slot
# because it takes no context, and it lives in one file rather than three
# copies because a fourth emitter (`_apply._reconcile_bench_cmake`) needs the
# same text and three verbatim copies is what drifts.
LIBM_PREAMBLE = _load("cmake/libm.cmake")
# What every generated target links INSTEAD of a bare `m`. Paired with
# LIBM_PREAMBLE: a reference without the preamble expands to nothing and
# silently links no libm at all.
LIBM_REF = "${JM_MATH_LIBRARY}"
#: gh-1452: where the root file needs libm resolved -- after `project()`,
#: before the combined library links it. The preamble goes right AFTER this
#: line, with the project-wide settings, so it never separates a target from
#: the comment above it. An anchor on CODE, not a marker in a comment: the
#: first version put `#<<libm_preamble>>` in a comment and cmake-format (a
#: pre-commit hook on this very template) joined it onto the line above. The
#: `.replace()` then matched nothing, the preamble was never inserted, and the
#: combined library silently linked no libm at all -- the fix doing nothing,
#: under a green suite, until a commit reformatted it.
_TOP_LIBM_ANCHOR = "set(CMAKE_POSITION_INDEPENDENT_CODE ON)\n"


def _insert_libm_preamble(text: str) -> str:
    """Put LIBM_PREAMBLE after the project settings, or fail at IMPORT.

    Asserted rather than trusted: an insertion that silently finds nothing
    is exactly how this shipped broken once. Failing here stops jm from
    starting, which is the loudest place a template regression can surface.
    """
    if text.count(_TOP_LIBM_ANCHOR) != 1:
        raise RuntimeError(
            "CMakeLists_top.cmake: expected exactly one "
            f"{_TOP_LIBM_ANCHOR!r} to anchor the libm preamble on, found "
            f"{text.count(_TOP_LIBM_ANCHOR)}. A formatter may have reflowed "
            "it; the combined library would otherwise link no libm (gh-1452)."
        )
    return text.replace(
        _TOP_LIBM_ANCHOR, _TOP_LIBM_ANCHOR + "\n" + LIBM_PREAMBLE, 1
    )


CMAKE_LISTS_TOP = _insert_libm_preamble(_load("cmake/CMakeLists_top.cmake"))
CMAKE_LISTS_MODULE = (
    LIBM_PREAMBLE + "\n" + _load("cmake/CMakeLists_module.cmake")
)
# gh-1034: the C test and benchmark a function-only module now gets, the
# same pair an object has always had.
MODULE_TEST_C = _load("c/src/module_test.c")
MODULE_BENCH_C = _load("c/src/module_bench.c")


def module_targets_block(
    cname: str,
    has_functions: bool,
    taken: "frozenset[str]" = frozenset(),
    extra_libs: Sequence[str] = (),
    *,
    owner: "INC.Owner",
) -> str:
    """CMake `test_`/`bench_<cname>_core` targets for a module (gh-1034).

    *owner* is the project, whose `[project] layout` places the sources
    (gh-2423).

    Empty unless the module declares at least one free function, so a module
    that is purely a container for objects renders byte-identically to before
    — each of its objects already carries this pair.

    Keyed on "declares a function" rather than on "declares no objects". A
    function-only predicate would mean adding an object to a module silently
    DELETED its test and benchmark targets, which is the kind of foot-gun
    `jm apply` would then dutifully reconcile away.

    gh-1061: `extra_libs` is everything the module's own `.so` links beyond
    `<cname>_core` and Python — its `extra_link_libs`, each member object's
    core, and each member's `depends_on ... link = true` closure. The pair
    used to link `<cname>_core` and libm and nothing else, built from the
    name alone, so a declared dependency had no path by which it could reach
    them and a module function calling a sibling core did not link.

    This is gh-254's lesson one target pair later. That issue made
    `link = true` ADDITIVE for a collocated object's own test/bench rather
    than a move onto the `.so`; gh-1034 then introduced this pair without
    inheriting it. The rule is now one sentence covering both kinds of test
    target: they link what the `.so` links, minus Python.
    """
    if not has_functions:
        return ""
    # gh-1046: a CMake target name is global, so emitting one the project
    # already declares in its own CMakeLists is a hard configure error rather
    # than an override. Every consumer hand-registered this pair *because* jm
    # did not generate it (the gh-1023 workaround), which means the projects
    # this feature was written for are exactly the ones it collided with.
    # Skipped per target, not per pair: a project that hand-registered only
    # the benchmark still gets the test.
    libs = _module_link_libs(cname, extra_libs)
    blocks = []
    if f"test_{cname}_core" not in taken:
        blocks.append(_module_test_target(cname, libs, owner))
    if f"bench_{cname}_core" not in taken:
        blocks.append(bench_target(cname, libs, owner))
    return "".join(blocks)


def _module_link_libs(cname: str, extra_libs: Sequence[str]) -> str:
    """The link-library argument for a module's test/bench pair (gh-1061).

    `<cname>_core` first, then each declared dependency in the order the
    module's `.so` link line carries it, then libm. With nothing declared
    this is the one-line form the pair has always rendered, so a module that
    depends on nothing churns only by libm's spelling.

    gh-1305: libm is `LIBM_REF`, never the bare name `m`. This pair is
    rendered into the MODULE's own CMakeLists, where a module named `m` has
    just defined a `MODULE_LIBRARY` target of that name — so the bare form
    did not merely link the wrong thing, it failed configure with *"Target
    "m" of type MODULE_LIBRARY may not be linked into another target"*, and
    `jm module m` plus any free function was unbuildable.

    Returns the text that follows `PRIVATE`, its own leading space included,
    so the multi-line form does not leave `PRIVATE ` with a trailing space on
    it — which cmake-lint rejects (C0303) and `make lint` gates on.
    """
    parts = [f"{cname}_core", *extra_libs, LIBM_REF]
    if len(parts) == 2:
        return " " + " ".join(parts)
    return "\n    " + "\n    ".join(parts)


#: The one-line labels above a C test and benchmark target. The component
#: templates spell the same lines; `_apply` keeps a label with its target
#: when it inserts before one.
TEST_LABEL = "# The C unit test; `ctest` runs it.\n"
BENCH_LABEL = "# The C benchmark; built, but not run by ctest.\n"


def _module_test_target(cname: str, libs: str, owner: "INC.Owner") -> str:
    """The `test_<cname>_core` CMake target for a module (gh-1034)."""
    slots = INC.native_slots(owner, cname)
    return (
        "\n" + TEST_LABEL + f"add_executable(test_{cname}_core\n"
        f"    ${{CMAKE_SOURCE_DIR}}/{slots['native_test_c']})\n"
        f"target_link_libraries(test_{cname}_core PRIVATE{libs})\n"
        f"target_include_directories(test_{cname}_core\n"
        f"    PRIVATE {INC.CMAKE_INC}{slots['native_test_inc']})\n"
        f"add_test(NAME test_{cname}_core COMMAND test_{cname}_core)\n"
    )


def bench_target(name: str, libs: str, owner: "INC.Owner") -> str:
    """The `bench_<name>_core` CMake target (gh-1034), *libs* being the text
    after ``PRIVATE``, its own leading space included.

    The one spelling of a bench target jm emits in Python: a module's
    (:func:`module_targets_block`) and the one `apply` appends to a
    component CMakeLists that predates the template's (gh-2423 folded that
    second copy in, which spelled the source path by hand).
    """
    slots = INC.native_slots(owner, name)
    return (
        "\n" + BENCH_LABEL + f"add_executable(bench_{name}_core\n"
        f"    ${{CMAKE_SOURCE_DIR}}/{slots['native_bench_c']})\n"
        f"target_link_libraries(bench_{name}_core PRIVATE{libs})\n"
        f"target_include_directories(bench_{name}_core\n"
        f"    PRIVATE {INC.CMAKE_INC}\n"
        f"            ${{CMAKE_SOURCE_DIR}}/{slots['native_bench_inc']})\n"
    )


def module_fn_smoke_calls(
    functions: list[dict], *, owner: "INC.Owner"
) -> "tuple[str, int]":
    """Body of a module's C smoke test, and its scaffold-check count.

    Mirrors an object's `step_c_smoke_test`, which is a `(void)`-cast call
    with the comment "verify it runs without crashing" and no assertion — the
    scaffold proves the symbol links and the call returns, and gh-806's
    "no assertions beyond the scaffold" note nags until a human adds a real
    one.

    A function whose parameters are not all scalars is emitted as a COMMENTED
    candidate rather than a call: synthesising a buffer for an array or a
    handle for a capsule is guesswork, and a scaffold that does not compile
    is worse than one that does not measure.

    gh-1060: an ``out_type`` out-parameter gets that same treatment, and for
    the same reason. jm injects it into the prototype it writes but it never
    enters ``params``, so it was invisible to both the argument list and the
    guard above — the scalar check passed and the call was emitted one
    argument short of the signature jm had just generated. Sizing the buffer
    is not an option either: ``out_size`` is an expression over the
    parameters (``"2 * span * sps + 1"``), so with every scalar zeroed it
    evaluates to 1, or 0, or divides by zero, and a scaffold that allocates
    from that is worse than one that does not call.

    gh-2765: a list-of-records function (``result_fields`` without
    ``single``) is the same case. `fn_c_decl` appends ``<struct> *result``
    and, unless ``max_results_param`` names the cap, ``size_t max_results``;
    neither is in ``params``. The record struct is the author's, so jm cannot
    size a local of it either.
    """
    from ._types import _CTYPE_META

    lines: list[str] = []
    for fn in functions:
        params = fn.get("params") or []
        zeros = [
            _CTYPE_META.get(p.get("type", ""), {}).get("zero") for p in params
        ]
        # gh-1591: the call names the function's C symbol.
        name = CSYM.stem(owner, fn["name"])
        # gh-1060, gh-2765: an out-parameter jm adds to the prototype itself
        # -- `out_type`'s `*out`, or a list of records' `*result` (plus
        # `max_results` unless a param names the cap) -- never enters
        # `params`, so the call below would be built short of the signature.
        # A `single` record is returned by value and adds none.
        if fn.get("out_type") or (
            fn.get("result_fields") and not truthy(fn.get("single"))
        ):
            lines.append(
                f"    /* TODO: {name}(...) writes into a caller-sized output"
                f" buffer jm cannot synthesise; call it here. */"
            )
        elif all(z is not None for z in zeros):
            # gh-1706: a `why = true` function's trailing `const char **why`
            # is jm's, not a manifest param, so it gets NULL -- "no reason
            # wanted", which the out-param convention allows.
            # gh-2683: a scalar out takes the address of a zeroed local, as
            # the binding passes it -- a literal 0 would be a NULL pointer
            # the kernel writes through.
            outs = [p for p in params if param_scalar_out(p)]
            args = [
                f"&{p['name']}" if param_scalar_out(p) else z
                for p, z in zip(params, zeros)
            ] + (["NULL"] if truthy(fn.get("why")) else [])
            lines.append(f"    /* {name}: verify it runs without crashing */")
            call = f"(void){name}({', '.join(args)});"
            if outs:
                lines.append("    {")
                lines += [
                    f"        {p['type']} {p['name']} = "
                    f"{_CTYPE_META[p['type']]['zero']};"
                    for p in outs
                ]
                lines.append(f"        {call}")
                lines.append("    }")
            else:
                lines.append(f"    {call}")
        else:
            lines.append(
                f"    /* TODO: {name}(...) takes a non-scalar argument jm"
                f" cannot synthesise; call it here. */"
            )
    if not lines:
        lines = ["    /* no functions declared yet */"]
    return "\n".join(lines), 0


def object_core_decl(component: str, header_only: bool) -> str:
    """The core library a component declares: OBJECT, or INTERFACE (gh-1311).

    A component whose C is entirely ``static inline`` in its header has no
    ``_core.c`` to compile, and an OBJECT library with no sources is a hard
    CMake **configure** error — not a link-time surprise, so the project does
    not build at all. The idiomatic answer is an INTERFACE library: it carries
    the include directories and nothing else.

    **The target keeps its name.** ``<comp>_core`` is what the test and bench
    targets link and what `_libwiring` looks for, so every downstream
    reference is unchanged — the only difference is the kind.

    That kind is also what keeps a header-only core OUT of ``lib<pkg>.so``,
    with no change to `_libwiring` at all: its detector matches
    ``add_library(<name> OBJECT``, and an INTERFACE library honestly answers
    "no" to *does this contribute an out-of-line symbol*. Wiring one in would
    be a configure error, because `$<TARGET_OBJECTS:>` resolves then
    (gh-984). Deriving the answer from the tree rather than a manifest table
    is what makes the new shape free here.

    Examples
    --------
    >>> print(object_core_decl("fir", header_only=False))
    # The component's C code, compiled once and linked into both its
    # Python extension and the project's C library.
    add_library(fir_core OBJECT fir_core.c)
    target_include_directories(
      fir_core PUBLIC ${CMAKE_SOURCE_DIR}/native/inc
                      ${CMAKE_SOURCE_DIR}/native/inc/<<inc_prefix>><<core_dir>>)
    >>> print(object_core_decl("ring", header_only=True))
    # The component's C code is all in its header, so there is nothing to
    # compile: this target only passes on the include directories.
    add_library(ring_core INTERFACE)
    target_include_directories(
      ring_core INTERFACE ${CMAKE_SOURCE_DIR}/native/inc
                          ${CMAKE_SOURCE_DIR}/native/inc/<<inc_prefix>><<core_dir>>)
    """
    inc = INC.CMAKE_INC
    if header_only:
        head = f"  {component}_core INTERFACE "
        return (
            "# The component's C code is all in its header, so there is"
            " nothing to"
            + chr(10)
            + "# compile: this target only passes on the include directories."
            + chr(10)
            + f"add_library({component}_core INTERFACE)"
            + chr(10)
            + "target_include_directories("
            + chr(10)
            + head
            + inc
            + chr(10)
            + " " * len(head)
            + f"{inc}/<<inc_prefix>><<core_dir>>)"
        )
    head = f"  {component}_core PUBLIC "
    return (
        "# The component's C code, compiled once and linked into both its"
        + chr(10)
        + "# Python extension and the project's C library."
        + chr(10)
        + f"add_library({component}_core OBJECT {component}_core.c)"
        + chr(10)
        + "target_include_directories("
        + chr(10)
        + head
        + inc
        + chr(10)
        + " " * len(head)
        + f"{inc}/<<inc_prefix>><<core_dir>>)"
    )


def core_scope(header_only: bool) -> str:
    """The keyword a core library's link/include lines must use (gh-1432).

    gh-1311 made a header-only core an **INTERFACE** library, and every
    `target_link_libraries` / `target_include_directories` beside it kept
    saying ``PUBLIC``. For an INTERFACE library ``INTERFACE`` is the only
    legal keyword -- CMake refuses the target outright -- so a header-only
    component could not declare a dependency at all:

        CMake Error: INTERFACE library can only be used with the
        INTERFACE keyword of target_link_libraries

    It is also what ``PUBLIC`` was reaching for: an INTERFACE library has
    no build of its own, so "mine and my consumers'" and "my consumers'"
    are the same statement.

    One function because the pair is emitted from FOUR places -- the
    `jm object` path and the `apply` rebuild, each for the collocated and
    the standalone shape -- which is exactly the arrangement `_render`'s
    own `component_core_decl` docstring says a gate exists to hold
    together. The scope and the library kind are one decision, so they are
    decided in one file.

    Examples
    --------
    >>> core_scope(header_only=True)
    'INTERFACE'
    >>> core_scope(header_only=False)
    'PUBLIC'
    """
    return "INTERFACE" if header_only else "PUBLIC"


def core_link_c(
    component: str, items: "list[str]", header_only: bool, *, include: bool
) -> str:
    """A core library's link or include line, or ``""`` for no items.

    The emitter the four call sites share, so the keyword cannot be right
    in one of them and wrong in the next.

    Examples
    --------
    >>> print(core_link_c("ring", ["dep_core"], True, include=False), end="")
    target_link_libraries(ring_core INTERFACE
        dep_core)
    >>> print(core_link_c("fir", ["/x"], False, include=True), end="")
    target_include_directories(fir_core PUBLIC
        /x)
    >>> core_link_c("fir", [], False, include=False)
    ''
    """
    if not items:
        return ""
    fn = "target_include_directories" if include else "target_link_libraries"
    joined = "\n    ".join(items)
    return f"{fn}({component}_core {core_scope(header_only)}\n    {joined})\n"


def component_core_decl(component: str, header_only: bool) -> str:
    """The core library for a standalone or module OBJECT (gh-1311).

    Peer of :func:`object_core_decl`, which serves the COLLOCATED shape
    (a module whose leaf name is also one of its objects). The two differ
    only in wording and wrapping -- this one notes that the core reaches
    the combined library as well as the Python DSO -- and they are
    separate functions for the same reason their templates are separate
    files. What must not differ is the OBJECT/INTERFACE decision, which
    is why both take the same flag and a gate asserts neither emits an
    OBJECT library for a header-only component.

    Examples
    --------
    >>> print(component_core_decl("fir", header_only=True))
    # The component's C code is all in its header, so there is nothing to
    # compile: this target only passes on the include directories.
    add_library(fir_core INTERFACE)
    target_include_directories(fir_core INTERFACE
        ${CMAKE_SOURCE_DIR}/native/inc
        ${CMAKE_SOURCE_DIR}/native/inc/<<inc_prefix>><<core_dir>>)
    """
    inc = INC.CMAKE_INC
    if header_only:
        return (
            "# The component's C code is all in its header, so there is"
            " nothing to"
            + chr(10)
            + "# compile: this target only passes on the include directories."
            + chr(10)
            + f"add_library({component}_core INTERFACE)"
            + chr(10)
            + f"target_include_directories({component}_core INTERFACE"
            + chr(10)
            + f"    {inc}"
            + chr(10)
            + f"    {inc}/<<inc_prefix>><<core_dir>>)"
        )
    return (
        "# The component's C code, compiled once and linked into both its"
        + chr(10)
        + "# Python extension and the project's C library."
        + chr(10)
        + f"add_library({component}_core OBJECT {component}_core.c)"
        + chr(10)
        + f"target_include_directories({component}_core PUBLIC"
        + chr(10)
        + f"    {inc}"
        + chr(10)
        + f"    {inc}/<<inc_prefix>><<core_dir>>)"
    )


CMAKE_LISTS_OBJECT_CORE = (
    LIBM_PREAMBLE + "\n" + _load("cmake/CMakeLists_object_core.cmake")
)
CMAKE_LISTS_COMPONENT = (
    LIBM_PREAMBLE + "\n" + _load("cmake/CMakeLists_component.cmake")
)
CMAKE_PC_IN = _load("cmake/package.pc.in")
CMAKE_CONFIG_IN = _load("cmake/packageConfig.cmake.in")
# ── CI workflows ───────────────────────────────────────────────────────────────
CI_GITHUB = _load("ci/github.yml")
CI_WOODPECKER = _load("ci/woodpecker.yml")
# ── Make ─────────────────────────────────────────────────────────────────────
MAKEFILE = _load("make/Makefile")
MAKEFILE_SIMPLE = _load("make/Makefile_simple")
MAKEFILE_SIMPLE_COMPONENT = _load("make/Makefile_simple_component")
# ── Doc ──────────────────────────────────────────────────────────────────────
DOXYFILE = _load("doc/Doxyfile")
DOCS_INDEX_MD = _load("doc/docs_index.md")
DOCS_API_MD = _load("doc/docs_api.md")
README_MD = _load("doc/README.md")
# ── TOML / config ────────────────────────────────────────────────────────────
ZENSICAL_TOML = _load("toml/zensical.toml")
PYPROJECT_TOML = _load("toml/pyproject.toml")
BOOTSTRAP_TOML = _load("toml/bootstrap.toml")
# ── Misc ─────────────────────────────────────────────────────────────────────
GITIGNORE = _load("misc/.gitignore")
GITATTRIBUTES = _load("misc/.gitattributes")
CLANG_TIDY = _load("misc/.clang-tidy")
CMAKE_PRESETS_JSON = _load("misc/CMakePresets.json")
# ── Python ───────────────────────────────────────────────────────────────────
MODULE_INIT_PY_EMPTY = _load("py/module_init_empty.py")
SUBPACKAGE_INIT_PY = _load("py/subpackage_init.py")
PACKAGE_INIT_PY = _load("py/package_init.py")
PACKAGE_INIT_PY_MINIMAL = _load("py/package_init_minimal.py")
PROJECT_TEST_PY = _load("py/project_test.py")
COMPONENT_PYI = _load("py/component.pyi")
PYTEST_TEST = _load("py/pytest_test.py")
MODULE_PYTEST_TEST = _load("py/module_pytest_test.py")
PYTEST_TEST_PURE = _load("py/pytest_test_pure.py")
MODULE_PYTEST_TEST_PURE = _load("py/module_pytest_test_pure.py")
COMPONENT_BENCH_PY = _load("py/component_bench.py")
COMPONENT_BENCH_PYTEST_BM = _load("py/component_bench_pytest_bm.py")
MODULE_BENCH_PY = _load("py/module_bench.py")
MODULE_BENCH_PYTEST_BM = _load("py/module_bench_pytest_bm.py")
# ── App scaffolds ────────────────────────────────────────────────────────────
APP_MAIN_C = _load("c/app_main.c")
APP_CONSOLE_CLI = _load("py/app_console_cli.py")
APP_PEP723 = _load("py/app_pep723.py")
APP_MAIN_FN_C = _load("c/app_main_fn.c")
APP_CONSOLE_CLI_FN = _load("py/app_console_cli_fn.py")
APP_PEP723_FN = _load("py/app_pep723_fn.py")
APP_MAIN_CMD_C = _load("c/app_main_cmd.c")
APP_CONSOLE_CLI_CMD = _load("py/app_console_cli_cmd.py")
APP_PEP723_CMD = _load("py/app_pep723_cmd.py")
# Empty tests package init — written as a blank __init__.py.
TESTS_INIT_PY = ""


#: The `<<…>>` forms that are DELIBERATE output, not an unfilled slot.
#:
#: `<<IMPLEMENT: name>>` marks where the author writes a body and
#: `<<MANUAL_STUB>>` a stub member jm does not own. Both survive into the
#: generated file on purpose. Matched by SHAPE rather than listed, since
#: `IMPLEMENT` carries the member's name with it.
DELIBERATE_MARKER = re.compile(r"<<(?:IMPLEMENT\b[^>]*|MANUAL_STUB)>>")

#: Anything still looking like a slot once those are set aside.
UNFILLED_SLOT = re.compile(r"<<([A-Za-z_][A-Za-z_0-9]*)>>")


def unfilled_slots(text: str) -> "set[str]":
    """The `<<slot>>` names *text* still carries, deliberate markers aside.

    gh-1199. NOT checked inside :func:`render` — rendering is layered, and a
    slot filled by a later pass is normal there. Measured when it was tried:
    the suite reported 1,557 failures over just two slots,
    `<<scaffold_checks>>` and `<<property_struct_fields>>`, both filled a pass
    later. So the question "did anything fill this" is only answerable at the
    moment a string becomes a FILE, which is where this is asked from.
    """
    # BOTH forms count, including the C-comment-wrapped `/*<<k>>*/`.
    #
    # gh-1199 set the wrapped form aside, for two reasons. One was that a
    # leftover there lands inside a comment — untidy rather than broken, since
    # the bare form is what reached live code (a cmake source filename). The
    # other was the price: counting it turned the suite red at 92 failures.
    #
    # Both reasons are gone. The 92 were one product shape — a `--no-state`
    # object whose header kept `/*<<property_struct_fields>>*/` — and gh-1200
    # fixed it at the source by making `render` sweep to a fixed point instead
    # of depending on ctx insertion order. Re-measured after that fix: 4
    # failures, all of them this module's own tests asserting the carve-out,
    # and no product path at all.
    #
    # "Untidy" was never a reason to ship an internal placeholder in a header
    # jm publishes; it was a reason not to fail the build over one while the
    # cause was unfixed. With the cause fixed, the carve-out only protects the
    # next regression, so it goes.
    return {
        m.group(1)
        for m in UNFILLED_SLOT.finditer(DELIBERATE_MARKER.sub("", text))
    }


#: How many times :func:`render` may re-sweep its own output. A nested slot
#: needs one extra sweep per level of nesting, and jm has one level
#: (`state_struct_decl` carries `/*<<property_struct_fields>>*/`). The bound
#: exists so a ctx value that contains its own key -- `{"x": "<<x>>"}` -- stops
#: rather than spins; it is not a limit anything real is near.
_RENDER_SWEEPS = 8


def bench_run(path: str, pytest_benchmark: bool) -> str:
    """The ``Run`` line of a scaffolded Python benchmark's docstring.

    One line while it fits the column target. Past it -- a long component
    or module name (gh-2514) -- the command is spelled with ``FILE`` and the
    path goes alone on an indented line of its own. A line that is one
    whitespace-free word is the one shape ruff's E501 forgives at any length
    (measured with jm's pinned ruff), since nothing could shorten it; the
    path is that word, so the docstring fits for any name, and the command
    is still one copy away.

    >>> bench_run("src/p/benchmarks/bench_w.py", False)
    'Run standalone:  python src/p/benchmarks/bench_w.py'
    >>> print(bench_run("src/p/" + "x" * 60 + ".py", True))
    Run, from the project root:  pytest --benchmark-only FILE, where FILE is
    <BLANKLINE>
        src/p/xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx.py
    """
    from ._docstring import STUB_TARGET_WIDTH

    if pytest_benchmark:
        line = f"Run: pytest {path} --benchmark-only"
        lead = "Run, from the project root:  pytest --benchmark-only FILE"
    else:
        line = f"Run standalone:  python {path}"
        lead = "Run standalone, from the project root:  python FILE"
    if len(line) <= STUB_TARGET_WIDTH:
        return line
    return f"{lead}, where FILE is\n\n    {path}"


def class_import(path: str, Component: str) -> str:
    """``from <path> import <Component>``, a generated file's import of
    the class it exercises, held to 79 columns (gh-2514).

    The same rule as the package's re-exports, through the same function
    (:func:`_object._fmt_from_import`): one line while it fits, ruff's
    parenthesised form with a magic trailing comma past it.

    >>> class_import("p.dsp", "Fir")
    'from p.dsp import Fir'
    """
    from ._object import _fmt_from_import

    return _fmt_from_import(path, [Component], relative=False, marker="")


def render_scaffold_py(template: str, ctx: dict) -> str:
    """Render a scaffolded Python test or benchmark (gh-1478).

    The templates import numpy (and the pytest face, pytest)
    unconditionally, and a ``void``-argument or ``--no-step`` object's file
    then never names it: ruff's ``F401`` on a fresh scaffold. Whether the
    file needs each is asked of the rendered text, the way the stubs decide
    ``os``/``Any``/numpy, rather than of a list of the shapes that happen to
    use arrays today. The blank lines the snippets met with are then laid
    out by :func:`_pyfmt.py_blank_lines`.

    gh-2571: the templates write their imports in isort's sections, one
    blank line apart. A dropped import that was the only one in its section
    takes one of the blank lines around it too, or the two sections it sat
    between would meet two blank lines apart, which ruff's ``I001`` reports.

    >>> render_scaffold_py("import numpy as np\\nx = 1\\n", {})
    'x = 1\\n'
    >>> render_scaffold_py("import numpy as np\\nx = np.ones(1)\\n", {})
    'import numpy as np\\nx = np.ones(1)\\n'
    >>> src = "import unittest\\n\\nimport numpy as np\\n\\nfrom p import G\\n"
    >>> print(render_scaffold_py(src + "G()\\n", {}), end="")
    import unittest
    <BLANKLINE>
    from p import G
    G()
    """
    from ._pyfmt import py_blank_lines

    text = render(template, ctx)
    for line, name in (
        ("import numpy as np", "np"),
        ("import pytest", "pytest"),
    ):
        lines = text.split("\n")
        if line not in lines:
            continue
        at = lines.index(line)
        del lines[at]
        # The section it leaves empty: a blank (or the top of the file)
        # above it, and a blank below.
        if (
            (at == 0 or not lines[at - 1])
            and at < len(lines)
            and not lines[at]
        ):
            del lines[at]
        without = "\n".join(lines)
        if not re.search(rf"\b{name}\.", without):
            text = without
    return py_blank_lines(text)


def render(template: str, ctx: dict) -> str:
    """Substitute every ``<<key>>`` in *template* from *ctx*, to a fixed point.

    Sweeps until the text stops changing rather than once, because a slot's
    VALUE may itself carry a slot: ``state_struct_decl`` is built with
    ``/*<<property_struct_fields>>*/`` nested inside it so the later properties
    pass can land its fields inside the braces.

    A single sweep made that work only when the dict happened to be ordered
    right. Substitution ran in ctx insertion order, so the nested token was
    filled if `state_struct_decl` was inserted first and left in the file if
    it was inserted second -- and those are exactly the two orders
    `make_state_ctx` uses: stateful objects insert the decl first and rendered
    correctly, `--no-state` objects insert the slot first and shipped a header
    reading `/*<<property_struct_fields>>*/` (gh-1200).

    Ordering a dict is not a property anything can see, which is why this went
    unnoticed through both branches of one function. Sweeping to a fixed point
    removes the question instead of answering it once.
    """
    # gh-1583: `<<inc_dir>>` (the -I directory, the same for every project) is
    # filled here for every render. The PER-PROJECT slot -- `<<inc_prefix>>`
    # -- depends on which layout the project is in, which only
    # its manifest says, so a template that uses one refuses a context that
    # does not carry it: a silent default would write the old layout into a
    # schema-8 project. Build the context with `_incpath.ctx_slots(owner)`.
    #
    # gh-1591: the symbol stem (`<<csym>>`/`<<CSYM>>`) is the same kind of
    # slot -- whether a project prefixes its symbols is a fact only its
    # manifest states -- and so the same check, not a second one.
    for _slot, _how in (
        *(
            (
                s,
                "the project's header layout; add `_incpath.ctx_slots("
                "<project root or manifest>)` to it (gh-1583)",
            )
            for s in INC.PROJECT_SLOTS
        ),
        *(
            (
                s,
                "the project's C symbol stem; add `_csym.slots(<project "
                "root or manifest>, <name>)` to it (gh-1591)",
            )
            for s in CSYM.SLOTS
        ),
        # gh-2423: and where a component's native test and benchmark sit,
        # which `[project] layout` decides.
        *(
            (
                s,
                "the project's native layout; add `_incpath.native_slots("
                "<project root or manifest>, <name>)` to it (gh-2423)",
            )
            for s in INC.NATIVE_SLOTS
        ),
    ):
        if f"<<{_slot}>>" in template and _slot not in ctx:
            raise ValueError(
                f"render: the template uses <<{_slot}>> and the context does"
                f" not carry {_how}"
            )
    # gh-1700: the array-argument converter every extension TU calls. Filled
    # for every render, like `inc_dir`, so no binding template can be handed
    # a context that forgot it -- a call to an undefined helper would not
    # compile, and a per-generator slot is how one generator forgets.
    ctx = {
        **INC.layout_slots(ctx),
        "jm_array_arg_c": _coerce.TU_HELPERS_C,
        **ctx,
    }
    doc = getattr(template, "doc", None)
    if doc is None and "<<jm_module_doc>>" in template:
        # A `PyTemplate` passed through a `str` method (`.replace`, a slice,
        # `+`) comes back a plain `str` without its `doc`, and the slot it
        # left would be written into the file as is (the gh-2640 smoke test
        # did this, its version test spliced in before render).
        raise TypeError(
            "render: the template holds <<jm_module_doc>> but no docstring;"
            " a str method dropped PyTemplate.doc -- render the template"
            " first, then edit the result"
        )
    if doc is not None:
        from ._docstring import docstring_literal

        # The module docstring of a `PyTemplate`: its slots filled like any
        # other, then written by the one docstring writer.
        ctx = {**ctx, "jm_module_doc": docstring_literal(render(doc, ctx))}
    result = template
    for _ in range(_RENDER_SWEEPS):
        before = result
        for k, v in ctx.items():
            if not isinstance(v, str):
                continue
            result = result.replace(f"/*<<{k}>>*/", v)
            result = result.replace(f"<<{k}>>", v)
        if result == before:
            break
    return result


def render_component_pyi(ctx: dict) -> str:
    """Render a standalone component's ``.pyi``, reflowed to 79 columns.

    gh-744. **The** way to render ``COMPONENT_PYI`` — every caller goes
    through here rather than ``render(COMPONENT_PYI, ctx)``, so the reflow
    cannot be applied on the write path and skipped on the compare path.
    That asymmetry is not hypothetical: it is exactly the bug gh-635 records
    for the C side, where ``apply`` formats the aggregator and
    ``status --check`` compares against the unformatted text, leaving a
    project permanently stale. ``tests/test_gh744_stub_width.py`` greps for
    direct ``render(COMPONENT_PYI, …)`` calls so a seventh call site added
    later cannot quietly reintroduce it.
    """
    from ._pyfmt import reflow_pyi

    # gh-1272: `import os` is decided HERE, from the rendered stub, because
    # this is the one place that has the whole of it. `make_state_ctx` set the
    # slot from `init_params_pyi` alone and its comment claimed the derivation
    # was general -- "derived from the rendered parts, so a new path shape
    # cannot forget the import" -- but it could only see the constructor, and
    # `make_methods_ctx` runs afterwards. A `path` METHOD parameter was the
    # new shape, and the stub annotated `str | os.PathLike` with no import.
    #
    # The annotation is the only thing that can need it, so a first pass with
    # the slot empty answers the question exactly, for every slot at once.
    # gh-1443: `Any` is decided the same way, and by the SAME predicate the
    # module-stub peer uses. It was hardcoded into the template's first line,
    # so a standalone stub imported it whether or not anything referenced it
    # -- ruff's `F401` on generated code, and the exact mirror of the module
    # peer's bug, which referenced it without importing it. Local import for
    # the reason given at `fn_py_surface` below: `_stubs` at module scope puts
    # `_render` into the `_object`/`_stubs` cycle.
    # gh-1478: numpy too, by the predicate the module peer asks -- the
    # template imported it unconditionally, an `F401` on every no-step stub.
    # The empty constructor also rendered `(self, )`, which ruff rewrites.
    from ._stubs import (
        _uses_any,
        _uses_literal,
        import_head,
        mark_positional_only,
        method_table_flags,
        numpy_imports,
        party_of,
    )

    params = ctx.get("init_params_pyi", "")
    ctx = {
        **ctx,
        "init_self_params_pyi": f"self, {params}" if params else "self",
    }
    probe = render(
        COMPONENT_PYI,
        {
            **ctx,
            "pyi_import_head": "",
        },
    )
    # gh-2571: the head in isort's sections, through the one layout every
    # stub writer's imports take. The typing names come from the slots the
    # context builders fill (`, Callable, Iterator`; `, Literal`).
    typing_names = [
        n.strip()
        for n in (
            ("Any," if _uses_any(probe) else "")
            + "final"
            + ctx.get("pyi_stream_typing", "")
            # gh-2736: asked of the probe, by the module peer's predicate.
            # It came from a slot only the property builder filled, so a
            # method's enum parameter annotated `Literal[...]` unimported.
            + (",Literal" if _uses_literal(probe) else "")
        ).split(",")
        if n.strip()
    ]
    objects = party_of(
        [ln for ln in ctx.get("pyi_object_imports", "").split("\n") if ln],
        str(ctx.get("package", "")),
    )
    ctx = {
        **ctx,
        "pyi_import_head": "\n".join(
            import_head(
                std=[
                    f"from typing import {', '.join(typing_names)}",
                    "import os" if _coerce.PATH_PY_TYPE in probe else "",
                ],
                third=[*numpy_imports(probe), *objects["third"]],
                first=objects["first"],
                local=objects["local"],
            )
        ),
    }
    # gh-2212: a member whose row takes no keywords is positional-only in
    # the stub, told by the binding this same context renders -- the module
    # peer, `_stubs.make_module_pyi`, asks the same function of its
    # fragments.
    stub = mark_positional_only(
        render(COMPONENT_PYI, ctx),
        {ctx["Component"]: method_table_flags(render(COMPONENT_EXT_C, ctx))},
    )
    return reflow_pyi(stub)


#: An assertion **statement** in the rendered C test. Anchored to the start of
#: the line on purpose: every emitter in `_context._state` writes the call as a
#: statement of its own, and anchoring is what keeps any prose in a comment
#: that happens to mention ``CHECK()`` out of the count. The unanchored form
#: got that wrong on its first run — and, back when the macro was stamped into
#: this template, its own ``#define`` too. gh-934 moved the definitions to
#: jm_test.h, so that second hazard is gone; the anchor stays for the first.
#:
#: ``REQUIRE`` counts as well, and must: it is an assertion like any other, and
#: ``obj_null_check`` emits one. Counting only ``CHECK`` would understate
#: JM_SCAFFOLD_CHECKS by one and make the gh-806 note claim an author had
#: written a test when they had not.
_CHECK_CALL = re.compile(r"^\s*(?:CHECK|REQUIRE)\s*\(", re.M)


def render_component_test_c(ctx: dict) -> str:
    """Render the C test scaffold and stamp how many checks it contains.

    gh-806. **The** way to render ``COMPONENT_TEST_C``. The count cannot come
    from the context dict: the checks are contributed by four independent
    slots (``obj_null_check``, ``getter_setter_test_c``, ``step_c_smoke_test``,
    ``reset_test_c``), each built by a different ``make_*_ctx``, and any
    arithmetic over them is a second implementation that drifts the first time
    a fifth slot is added. Counting the rendered text is a measurement of the
    file being written, so it cannot disagree with it.

    A call site that skipped this would leave ``JM_SCAFFOLD_CHECKS`` defined
    as nothing and the generated C would not compile — deliberately loud,
    since the alternative is a silent banner that never fires.
    """
    text = render(COMPONENT_TEST_C, ctx)
    checks = len(_CHECK_CALL.findall(text))
    return text.replace("/*<<scaffold_checks>>*/", str(checks))


# ── Multi-object module support ──────────────────────────────────────────────
#
# A "module" is a single .so that hosts multiple Python types ("objects").
# COMPONENT_TYPE_SECTION (loaded above, shared with the standalone
# `_ext.c`) is the per-object block (struct + methods + PyTypeObject) without
# file headers or PyMODINIT_FUNC; `render_type_section` renders it into each
# object's `<module>_ext_<obj>.c` fragment. The module's own `<module>_ext.c`
# is `render_module_ext_aggregator`: header, an #include per fragment, and
# PyMODINIT_FUNC -- the one render of it, whatever the module holds (gh-2070).
#
# <<module>> must be in the ctx passed to COMPONENT_TYPE_SECTION; it equals
# the component name for standalone components, or the module name otherwise.

# The `_core.h` include a module object's section opens with, after its banner.
_TYPE_CORE_INCLUDE = '#include "<<core_include>>"\n\n'


def render_type_section(ctx: dict) -> str:
    """Render one module object's type section from ``COMPONENT_TYPE_SECTION``.

    The section is the same file a standalone object's ``_ext.c`` splices in
    at import; what a module adds is the object's own ``_core.h`` include,
    placed after the object's banner (a module's file head includes only the
    module's headers, never each object's). Every module path -- the
    aggregated ``_ext.c`` and the per-object fragment -- renders the section
    through here, so none can forget the include.

    Parameters
    ----------
    ctx : dict
        The object's component context, as for ``COMPONENT_EXT_C``.

    Returns
    -------
    str
        The rendered section, ending in the ``PyTypeObject``'s ``};``.
    """
    return render(
        COMPONENT_TYPE_SECTION,
        {**ctx, "type_core_include": _TYPE_CORE_INCLUDE},
    )


MODULE_EXT_C_HEADER = """\
/*
 * <<module>>_ext.c — Python extension module <<module>>
 *
 * Objects: <<object_list>>
 */

#define PY_SSIZE_T_CLEAN
#include <Python.h>
#define NPY_NO_DEPRECATED_API NPY_1_7_API_VERSION
#include <numpy/arrayobject.h>
#include "<<inc_prefix>>clib_common.h"
<<module_extra_includes>>
<<module_core_include>>
<<jm_array_arg_c>>"""

MODULE_EXT_C_FOOTER = """\

/* ======================================================== */
/* Module                                                    */
/* ======================================================== */

<<module_methods_def>>static PyModuleDef <<module>>_moduledef = {
    PyModuleDef_HEAD_INIT,
    .m_name    = "<<module_leaf>>",
    .m_doc     = <<module_doc_c>>,
    .m_size    = -1,
    .m_methods = <<module_m_methods>>,
};

PyMODINIT_FUNC
PyInit_<<module_leaf>>(void)
{
    import_array();
<<type_ready_checks>>
    PyObject *m = PyModule_Create(&<<module>>_moduledef);
    if (!m) return NULL;
<<add_object_calls>><<enum_publish>><<procglobal>>
    return m;
}
"""


def _fn_c_params(
    params: list[tuple],
) -> tuple[list[str], str]:
    """Return (c_parts, suppress_lines) for a list of param tuples.

    Each param is either ``(name, type)`` or ``(name, type, out)`` where the
    optional third element is a bool. Array params ("type[]") expand to
    ``(const elem_t *name, size_t name_len)`` by default; when ``out=True``
    the ``const`` is dropped so the function can write through the pointer
    (gh-72). A scalar with ``out=True`` becomes ``T *name``: a value the
    function writes back, which the binding returns (gh-2683).

    Returns the parts as a **list**, deliberately (gh-1072). It used to
    return them already joined, with `void` substituted for the empty case —
    and two callers then appended the parameters jm generates, producing
    ``f(void, row_t *result, size_t max_results)``, which is not C. A list
    has nothing to append to after the placeholder decision, because the
    decision has not been made yet: `c_param_list` makes it, last, from the
    complete list.
    """
    c_parts: list[str] = []
    suppress_parts: list[str] = []
    for p in params:
        n, t = p[0], p[1]
        is_out = bool(p[2]) if len(p) > 2 else False
        if t == "path":
            # gh-353: a path arg crosses as a borrowed PyBytes (the binding
            # coerces with PyUnicode_FSConverter); the C function receives a
            # plain `const char *` it copies during the call (gh-219 UAF).
            c_parts.append(f"{_coerce.PATH_C_TYPE}{n}")
            suppress_parts.append(f"(void){n};")
        elif is_array_param_type(t):
            elem_disp = array_elem_ctype(t)
            qual = "" if is_out else "const "
            c_parts.append(f"{qual}{elem_disp} *{n}")
            c_parts.append(f"size_t {n}_len")
            suppress_parts.append(f"(void){n};")
            suppress_parts.append(f"(void){n}_len;")
        else:
            # gh-2683: a scalar `out` is a value the function writes back,
            # so it takes the address the binding passes. It was declared
            # by value, and bound as an input the caller had to pass.
            c_parts.append(f"{t} *{n}" if is_out else f"{t} {n}")
            suppress_parts.append(f"(void){n};")
    suppress = "    " + " ".join(suppress_parts) if suppress_parts else ""
    return c_parts, suppress


def _scalar_c_param(p: tuple) -> str:
    """C declaration for one non-array param (out_type / result_fields paths).

    gh-353: a ``path`` arg crosses as a borrowed ``const char *`` (the binding
    coerces it with ``PyUnicode_FSConverter``); an enum arg is already typed
    ``int`` in the manifest, so it needs no special case here.
    """
    n, t = p[0], p[1]
    if t == "path":
        return f"{_coerce.PATH_C_TYPE}{n}"
    return f"{t} {n}"


def fn_c_decl(
    fn_name: str,
    params: list[tuple],
    return_type: str,
    out_type: str = "",
    result_fields: list[dict] | None = None,
    max_results_param: str = "",
    variable_output: bool = False,
    why: bool = False,
    single: bool = False,
) -> str:
    """One-line C declaration: 'return_type fn_name(c_params);'

    why: when set (gh-1706), a trailing ``const char **why`` is appended LAST,
    after every parameter jm adds itself -- the out-param a function uses to
    name the reason it refused, which the binding raises.

    out_type: if set, inserts '{out_type} *out' after array params and
    forces the return type to void (output is returned via the pointer).

    variable_output: when set (a #318 self-sizing output), '{out_type} *out'
    is appended LAST instead of after the array params, so the C signature
    matches the binding's call (which appends the self-allocated buffer last).

    result_fields: if set, forces return type to size_t (count) and
    appends '{return_type} *result' (plus 'size_t max_results' when
    max_results_param is empty, meaning the cap is not already a named
    param).

    single: with result_fields (gh-2755), the function returns ONE record,
    the ``return_type`` struct by value, so the declaration is the plain
    ``return_type fn_name(params)`` -- no result buffer, no count.
    """
    result_fields = [] if single else (result_fields or [])
    if result_fields:
        rt_disp = return_type
        c_parts, _ = _fn_c_params(params)
        # gh-1072: the result buffer joins the list BEFORE it is joined into
        # text. Appending it to an already-rendered list is what produced
        # `f(void, row_t *result, size_t max_results)`.
        c_parts = list(c_parts) + [f"{rt_disp} *result"]
        if not max_results_param:
            c_parts.append("size_t max_results")
        c_parts += _why_c_params(why)
        return f"size_t {fn_name}({c_param_list(c_parts)});\n"
    if out_type:
        arr_p = [p for p in params if is_array_param_type(p[1])]
        scl_p = [p for p in params if not is_array_param_type(p[1])]
        # gh-128: out_type may carry a [param_name] size annotation
        # (e.g. "float64[M]").  Resolve to the underlying C type so the
        # declaration emits "double *out", not the invalid "float64[M] *out".
        # gh-1180: `str` is a PYTHON-side shape, not a C type — the C the
        # author writes takes a `char *`, and it is jm that turns the written
        # bytes into a `str`.
        if out_type == "str":
            _out_ctype, out_disp = "char", "char"
        else:
            _out_ctype, _ = parse_out_type(out_type)
            out_disp = _out_ctype
        c_parts: list[str] = []
        for p in arr_p:
            n, t = p[0], p[1]
            qual = "" if (len(p) > 2 and p[2]) else "const "
            c_parts.append(f"{qual}{array_elem_ctype(t)} *{n}")
            c_parts.append(f"size_t {n}_len")
        if not variable_output:
            c_parts.append(f"{out_disp} *out")
        for p in scl_p:
            c_parts.append(_scalar_c_param(p))
        if variable_output:
            c_parts.append(f"{out_disp} *out")
        c_parts += _why_c_params(why)
        _decl_ret = _out_fn_return_disp(return_type, variable_output)
        return f"{_decl_ret} {fn_name}({c_param_list(c_parts)});\n"
    ret_disp = return_type
    c_parts, _ = _fn_c_params(params)
    c_parts += _why_c_params(why)
    return f"{ret_disp} {fn_name}({c_param_list(c_parts)});\n"


def _why_c_params(why: bool) -> "list[str]":
    """``[WHY_C_PARAM]`` for a ``why = true`` function, else ``[]``."""
    return [WHY_C_PARAM] if why else []


def _with_why(
    c_parts: "list[str]", suppress: str, why: bool
) -> "tuple[list[str], str]":
    """*c_parts* and the stub's ``(void)`` line, with the ``why`` param."""
    if not why:
        return c_parts, suppress
    return (
        list(c_parts) + [WHY_C_PARAM],
        f"{suppress} (void)why;" if suppress else "    (void)why;",
    )


#: The C return type an `out_type` function is DECLARED with.
#:
#: gh-1180. Both emitters hardcoded `void`, while the binding for a
#: `variable_output` function reads an integer return as the written length
#: (`size_t _n = (size_t)fn(...)`). A project declaring `return_type =
#: "size_t"` alongside `out_type` therefore got a header saying `void` and a
#: binding assigning from it — generated C that does not compile. Reproduced
#: on main before this change with a plain `out_type = "double"`, so it is not
#: something the `str` shape introduced; that shape only made it unavoidable,
#: because a string output has no length without one.
#:
#: `void` stays the answer for every function that declares no return, which
#: is the default and the overwhelming majority.
def _out_fn_return_disp(return_type: str, variable_output: bool) -> str:
    if not variable_output:
        return "void"
    meta = _CTYPE_META.get(return_type)
    if meta and meta.get("kind") == "int":
        return return_type
    return "void"


def fn_c_inline_stub(
    fn_name: str,
    params: list[tuple],
    return_type: str,
    out_type: str = "",
    result_fields: list[dict] | None = None,
    max_results_param: str = "",
    variable_output: bool = False,
    why: bool = False,
    single: bool = False,
) -> str:
    """C body stub for embedding in ``_core.h`` as ``static inline``.

    Emits the full ``static inline`` definition so callers see the body at
    compile time.  No entry is written to ``_core.c``.  Intended for pure,
    stateless functions that benefit from inlining at every call site.

    It is :func:`fn_c_stub` with a storage class, not a second rendering of
    the signature: the binding calls an inline function exactly as it calls
    any other, so the two must agree on every shape. A separate copy kept
    the scalar shape only, and ``--inline --out-type`` scaffolded a stub with
    no ``out`` that the binding called with one, which does not compile.

    Parameters
    ----------
    fn_name : str
        C function name (without module prefix).
    params : list of (name, type)
        The function's parameters, scalar or array.
    return_type : str
        C return type string (e.g. ``"int16_t"``, ``"float"``).
    out_type, result_fields, max_results_param, variable_output, why, single
        As for :func:`fn_c_decl`, whose signature this matches.

    Returns
    -------
    str
        ``static inline`` C source ready to splice into ``_core.h``.

    Examples
    --------
    >>> print(fn_c_inline_stub("clip_f32", [("x", "float"), ("lo", "float")], "float"))
    /* <<IMPLEMENT: clip_f32>> */
    static inline float
    clip_f32(float x, float lo)
    {
        (void)x; (void)lo;
        return (float)0.0f; /* placeholder */
    }
    <BLANKLINE>
    >>> print(fn_c_inline_stub("mag", [("x", "float[]")], "void", out_type="float"))
    /* <<IMPLEMENT: mag>> */
    static inline void
    mag(const float *x, size_t x_len, float *out)
    {
        (void)x; (void)x_len; (void)out;
    }
    <BLANKLINE>
    """
    return fn_c_stub(
        fn_name,
        params,
        return_type,
        out_type=out_type,
        result_fields=result_fields,
        max_results_param=max_results_param,
        variable_output=variable_output,
        why=why,
        single=single,
        storage="static inline ",
    )


def extra_cmake_name(dirname: str) -> str:
    """The CMake hook a ``native/src/<dirname>/CMakeLists.txt`` includes.

    One spelling for both directions: `with_extra_cmake` writes the include
    line from it, and `_hollow` reads the file it names when deciding whether
    a test or benchmark is compiled (gh-1432) -- a hook the scanner looked for
    under another name would be a wired target reported as unbuilt.

    Examples
    --------
    >>> extra_cmake_name("fir")
    'fir_extra.cmake'
    """
    return f"{dirname}_extra.cmake"


def with_extra_cmake(text: str, dirname: str) -> str:
    r"""*text* -- a ``native/src/<dirname>/CMakeLists.txt`` -- with its hook.

    gh-1351. A component's or module's own CMakeLists is glue: ``jm apply``
    re-renders it, so a free-standing rule an author adds there --
    ``target_compile_definitions(<comp>_core ...)``, a compile option, a
    ``find_package`` -- is dropped by the next apply. gh-275 / gh-271 / gh-1301
    keep three recognised shapes in place; the set of CMake statements is
    open-ended, and every keyword added to that list freezes the file instead
    of merging it.

    So the answer is the one jm gives C: a file jm includes and never writes.
    Every CMakeLists jm renders under ``native/src/<dirname>/`` ends by
    including ``<dirname>_extra.cmake`` beside it. ``OPTIONAL`` makes the line
    inert until the author creates the file, so there is nothing to detect and
    no manifest key to set -- whether a hook exists is a fact about the
    directory (gh-1202's lesson), and CMake is the thing that asks.

    Named for the DIRECTORY, not the object: a collocated module object shares
    its module's CMakeLists, so they share one hook and one include.

    Examples
    --------
    >>> print(with_extra_cmake("add_library(o_core OBJECT o_core.c)\n", "o"))
    add_library(o_core OBJECT o_core.c)
    <BLANKLINE>
    # Your own CMake for this directory goes in o_extra.cmake beside this
    # file: it is included here and never overwritten. This file is
    # regenerated by just-makeit.
    include(${CMAKE_CURRENT_LIST_DIR}/o_extra.cmake OPTIONAL)
    <BLANKLINE>
    """
    hook = extra_cmake_name(dirname)
    return (
        text.rstrip("\n")
        + "\n\n"
        + f"# Your own CMake for this directory goes in {hook}"
        " beside this\n"
        "# file: it is included here and never overwritten. This file is\n"
        "# regenerated by just-makeit.\n"
        f"include(${{CMAKE_CURRENT_LIST_DIR}}/{hook} OPTIONAL)\n"
    )


def fn_c_stub(
    fn_name: str,
    params: list[tuple],
    return_type: str,
    out_type: str = "",
    result_fields: list[dict] | None = None,
    max_results_param: str = "",
    variable_output: bool = False,
    why: bool = False,
    single: bool = False,
    storage: str = "",
) -> str:
    """C implementation stub for <module>_core.c (public, no _impl suffix).

    out_type, variable_output, result_fields, why and single extend the
    signature in the same way as fn_c_decl; see that function's docstring
    for the semantics. *storage* prefixes the return type (``"static inline
    "`` for :func:`fn_c_inline_stub`); it is the only way the two stubs
    differ. A ``single`` record's stub returns the zeroed struct
    (`_types.zero_return`, gh-2755), as a single-record method's does.

    >>> print(fn_c_stub("scene", [("fc", "double")], "scene_t",
    ...       result_fields=[{"name": "r", "type": "double"}], single=True))
    /* <<IMPLEMENT: scene>> */
    scene_t
    scene(double fc)
    {
        (void)fc;
        return (scene_t){0}; /* placeholder */
    }
    <BLANKLINE>
    """
    result_fields = [] if single else (result_fields or [])
    if result_fields:
        rt_disp = return_type
        c_parts, suppress = _fn_c_params(params)
        # gh-1072: same order as `fn_c_decl` above, and it has to be — the
        # stub's signature must match the prototype character for character.
        c_parts = list(c_parts) + [f"{rt_disp} *result"]
        if not max_results_param:
            c_parts.append("size_t max_results")
        suppress_extra = " (void)result;"
        if not max_results_param:
            suppress_extra += " (void)max_results;"
        if why:
            c_parts.append(WHY_C_PARAM)
            suppress_extra += " (void)why;"
        suppress_line = (
            (suppress + suppress_extra)
            if suppress
            else ("    " + suppress_extra.strip())
        )
        return (
            f"/* <<IMPLEMENT: {fn_name}>> */\n"
            f"{storage}size_t\n"
            f"{fn_name}({c_param_list(c_parts)})\n"
            f"{{\n"
            + suppress_line
            + "\n"
            + "    return 0; /* placeholder */\n"
            + "}\n"
        )
    if out_type:
        arr_p = [p for p in params if is_array_param_type(p[1])]
        scl_p = [p for p in params if not is_array_param_type(p[1])]
        # gh-128: resolve numpy dtype + size annotation → C type.
        # gh-1180: see fn_c_decl — `str` names the Python shape, and the C
        # the author implements takes a `char *`.
        if out_type == "str":
            _out_ctype, out_disp = "char", "char"
        else:
            _out_ctype, _ = parse_out_type(out_type)
            out_disp = _out_ctype
        c_parts: list[str] = []
        suppress_parts: list[str] = []
        for p in arr_p:
            n, t = p[0], p[1]
            qual = "" if (len(p) > 2 and p[2]) else "const "
            c_parts.append(f"{qual}{array_elem_ctype(t)} *{n}")
            c_parts.append(f"size_t {n}_len")
            suppress_parts += [f"(void){n};", f"(void){n}_len;"]
        if not variable_output:
            c_parts.append(f"{out_disp} *out")
            suppress_parts.append("(void)out;")
        for p in scl_p:
            n = p[0]
            c_parts.append(_scalar_c_param(p))
            suppress_parts.append(f"(void){n};")
        if variable_output:
            c_parts.append(f"{out_disp} *out")
            suppress_parts.append("(void)out;")
        if why:
            c_parts.append(WHY_C_PARAM)
            suppress_parts.append("(void)why;")
        suppress = "    " + " ".join(suppress_parts) if suppress_parts else ""
        _stub_ret = _out_fn_return_disp(return_type, variable_output)
        _stub_zero = _CTYPE_META.get(return_type, {}).get("zero")
        _stub_ret_line = (
            f"    return ({_stub_ret}){_stub_zero}; /* placeholder */"
            if _stub_ret != "void"
            else ""
        )
        return (
            f"/* <<IMPLEMENT: {fn_name}>> */\n"
            f"{storage}{_stub_ret}\n"
            f"{fn_name}({c_param_list(c_parts)})\n"
            f"{{\n"
            + (suppress + "\n" if suppress else "")
            + (_stub_ret_line + "\n" if _stub_ret_line else "")
            + "}\n"
        )
    ret_disp = return_type
    ret_meta = _CTYPE_META.get(return_type)
    c_parts, suppress = _fn_c_params(params)
    c_parts, suppress = _with_why(c_parts, suppress, why)
    c_ret_line = (
        f"    return ({ret_disp}){ret_meta['zero']}; /* placeholder */"
        if ret_meta
        else (
            f"    {zero_return(return_type)} /* placeholder */"
            if single
            else ""
        )
    )
    return (
        f"/* <<IMPLEMENT: {fn_name}>> */\n"
        f"{storage}{ret_disp}\n"
        f"{fn_name}({c_param_list(c_parts)})\n"
        f"{{\n"
        + (suppress + "\n" if suppress else "")
        + (c_ret_line + "\n" if c_ret_line else "")
        + "}\n"
    )


def _build_params_parse(
    params: list[dict],
    enums: "dict[str, list[str]] | None" = None,
) -> tuple[str, str, str]:
    """Build parse block + C call args + cleanup for a named multi-param method.

    params: list of {"name": str, "type": str}
      Scalar types come from _CTYPE_META.
      Array types end with '[]', e.g. "float _Complex[]"; their element type
      must be in _CTYPE_TO_NPY.  Array params expand to two C args:
      (const elem_t *name, size_t name_len).

    Returns (parse_block, call_args_c, cleanup):
      parse_block  — indented C code: a kwlist, declarations,
                     PyArg_ParseTupleAndKeywords (positional-or-keyword), array
                     conversion and error-exit paths with partial cleanup. The
                     caller's wrapper must take a ``PyObject *kwds`` parameter.
      call_args_c  — comma-sep C variables/expressions for the downstream call
      cleanup      — Py_DECREF lines for all acquired numpy arrays (empty string
                     when no array params); caller must emit before every return
    """
    decl_lines: list[str] = []  # before PyArg_ParseTuple
    addr_exprs: list[str] = []  # &name args for PyArg_ParseTuple
    fmt_chars: list[str] = []  # format characters
    conv_lines: list[str] = []  # after PyArg_ParseTuple (scalars needing to_c)
    arr_acq: list[str] = []  # array acquisition lines (after ParseTuple)
    call_args: list[str] = []  # final C args to pass
    arr_names: list[str] = []  # arr variable names for Py_DECREF cleanup
    # gh-2657: the defaulted arrays among them, which may still be NULL.
    nullable_arrs: set[str] = set()
    # gh-353: borrowed path PyBytes (from PyUnicode_FSConverter). DECREF'd only
    # AFTER the C call (the C side copies the string during the call — gh-219
    # UAF), and on every pre-call error path before returning NULL.
    #
    # gh-2689: EVERY path, not those declared so far. The parse has converted
    # them all before any acquisition runs, so an array refused after it, an
    # enum, a capsule -- each owes every path, whichever side of it the path
    # was declared; `_coerce.held_release` is the one emitter of that debt.
    path_names: list[str] = [p["name"] for p in params if p["type"] == "path"]

    for p in params:
        pname = p["name"]
        ptype = p["type"]

        if param_scalar_out(p):
            # gh-2683: an output the C function writes. Python does not pass
            # it, so it takes no format char, address or kwarg; the binding
            # declares it zeroed and passes its address. `_outs_return_c`
            # returns it after the call.
            decl_lines.append(
                f"    {ptype} {pname} = {_CTYPE_META[ptype]['zero']};"
            )
            call_args.append(f"&{pname}")
        elif ptype == "path":
            # gh-353: the shared file-handler pattern (_coerce) — a
            # str | os.PathLike coerces with O& + PyUnicode_FSConverter into a
            # borrowed PyBytes; pass PyBytes_AS_STRING to the const char * arg.
            # Same primitives the handle generator uses for a `path` create-arg.
            decl_lines.append("    " + _coerce.path_decl(pname))
            fmt_chars.append(_coerce.path_fmt())
            addr_exprs.append(_coerce.path_addr(pname))
            call_args.append(_coerce.path_call_expr(pname))
        elif ptype == "bytes":
            # gh-1272: `bytes` is the OTHER pseudo-type, and this face had an
            # arm for one of the two — so a `path` function param worked and
            # a `bytes` one raised `KeyError: 'bytes'` from inside
            # `_CTYPE_META`, four lines down. `_types.PSEUDO_TYPES` is the
            # SSOT for the pair and `_config._usable_ctype` was already
            # answering "yes, a binding exists" for both.
            #
            # No release: `y#` borrows the object's buffer rather than taking
            # a reference, and the args tuple keeps it alive for the call.
            decl_lines.extend("    " + ln for ln in _coerce.bytes_decl(pname))
            fmt_chars.append(_coerce.bytes_fmt())
            addr_exprs.append(_coerce.bytes_addr(pname))
            call_args.append(_coerce.bytes_call_exprs(pname))
        elif p.get("enum"):
            # gh-353 (mirrors _handle's enum-validate in render_tp_init): parse
            # the choice string with `s`, validate to its SSOT int via
            # _enumfind; a `< 0` raises ValueError after cleaning up any
            # arrays / path objects acquired so far, then pass the validated int.
            ename = p["enum"]
            fmt_chars.append("s")
            # gh-240/gh-353: a defaulted enum is optional — its C local seeds to
            # the default choice string so an omitted arg validates to that
            # choice's index. A required enum seeds to "" (an invalid choice,
            # but PyArg fills it before _enumfind runs).
            _edflt = p.get("default") or ""
            decl_lines.append(f'    const char *{pname} = "{_edflt}";')
            addr_exprs.append(f"&{pname}")
            # The conversions run before `arr_acq`, so no array is held yet:
            # naming one here (an array declared before the enum) was an
            # undeclared identifier, and only the paths are owed.
            prior = _coerce.held_release(paths=path_names)
            # gh-1026: one emitter, so the refusal a caller meets does not
            # depend on which surface the enum was declared on. This site is
            # the one the issue names: it said only `invalid sample_type
            # '%s'` while a method parameter for the SAME enum in the SAME
            # manifest named the choices, because gh-1021 fixed one copy.
            from . import _enumc

            conv_lines.append(
                _enumc.validate_c(pname, ename, enums, cleanup=prior)
            )
            call_args.append(f"_arg_{pname}")
        elif is_array_param_type(ptype):
            elem_ct = array_elem_ctype(ptype)
            npy_enum = _CTYPE_TO_NPY[elem_ct]
            elem_disp = elem_ct
            obj_var = f"{pname}_obj"
            arr_var = f"{pname}_arr"

            decl_lines.append(f"    PyObject *{obj_var} = NULL;")
            fmt_chars.append("O")
            addr_exprs.append(f"&{obj_var}")

            # Build error path: decref all arrays + path objects (gh-353)
            # acquired so far.
            prior_decrefs = _coerce.held_release(
                arr_names, path_names, nullable_arrs
            )
            # gh-2657: as _context/_parse.py's branch -- a defaulted array is
            # acquired inside a branch, into `got`, only when it was passed.
            defaulted = _coerce.defaulted_array(p)
            acq_var = f"{pname}_got" if defaulted else arr_var
            acq_start = len(arr_acq)
            is_out = param_writable(p)
            npy_flags = (
                "NPY_ARRAY_C_CONTIGUOUS | NPY_ARRAY_WRITEABLE"
                if is_out
                else "NPY_ARRAY_C_CONTIGUOUS"
            )
            const_qual = "" if is_out else "const "
            # gh-581: an `out` param names the caller's own buffer, so require
            # the exact dtype before FROM_OTF gets a chance to cast it into a
            # temp the callee fills and we then discard. Mirrors the same guard
            # in _context/_parse.py — the two builders must not drift.
            if is_out:
                arr_acq.append(
                    _coerce.out_buffer_guard(
                        obj_var,
                        npy_enum,
                        label=pname,
                        decrefs=prior_decrefs.strip(),
                    ).rstrip("\n")
                )
            arr_acq.append(
                f"    PyArrayObject *{acq_var} = (PyArrayObject *)"
                f"\n"
                f"        {_coerce.array_arg(obj_var, npy_enum, npy_flags, pname, _coerce.str_hint(p))};\n"
                f"    if (!{acq_var}) {{{prior_decrefs} return NULL; }}"
            )
            # gh-805 §C: the module-function copy of _context/_parse.py's
            # branch. Both call the one emitter rather than each spelling the
            # length out — this pair is already the documented peer shape, and
            # an interleave factor applied to only one of them is exactly the
            # drift that costs a buffer overrun in whichever face was missed.
            # gh-1999: and the elements_per_sample guard beside it, both
            # through the one emitter every acquisition site calls.
            _shape = _coerce.array_shape_guard(
                p, acq_var, prior_decrefs.strip()
            )
            # gh-2945: an omittable array's guards run only once it is
            # known to have elements, inside its own branch.
            if _shape and not defaulted:
                arr_acq.append(_shape.rstrip("\n"))
            if defaulted:
                arr_acq[acq_start:] = [
                    _coerce.defaulted_array_acq(
                        pname,
                        obj_var,
                        arr_var,
                        f"{const_qual}{elem_disp}",
                        "\n".join(arr_acq[acq_start:]),
                        acq_var,
                        _coerce.elements_per_sample(p),
                        _shape,
                    )
                ]
                nullable_arrs.add(arr_var)
            else:
                arr_acq.append(
                    f"    {const_qual}{elem_disp} *{pname} = "
                    f"({const_qual}{elem_disp} *)PyArray_DATA({arr_var});\n"
                    + _coerce.array_len_c(
                        pname, arr_var, _coerce.elements_per_sample(p)
                    )
                )
            arr_names.append(arr_var)
            call_args.extend([pname, f"{pname}_len"])
        elif p.get("capsule"):
            # gh-432: a foreign C pointer crossing as a named PyCapsule.
            # The unwrap is `capsule_unwrap_c`, the method face's own
            # emitter -- this branch was a second copy of it that raised the
            # raw AttributeError of the `._capsule` lookup where the method
            # raises gh-2355's TypeError naming the capsule wanted. It runs
            # in conv_lines, after the parse has converted every path and
            # before any array is acquired, so its failure owes the paths.
            from ._context._parse import capsule_nullable, capsule_unwrap_c

            obj_var = f"{pname}_obj"
            decl_lines.append(f"    PyObject *{obj_var} = Py_None;")
            fmt_chars.append("O")
            addr_exprs.append(f"&{obj_var}")
            conv_lines.append(
                capsule_unwrap_c(
                    pname,
                    ptype,
                    p["capsule"],
                    obj_var,
                    (
                        _coerce.held_release(paths=path_names)
                        + " return NULL;"
                    ).lstrip(),
                    allow_none=capsule_nullable(p),
                )
            )
            call_args.append(pname)
        else:
            # gh-2144: the method face's one tuple-parse slot, which this
            # face had a line-for-line copy of (format char, gh-240 default
            # seed, gh-1887 complex seed, the cast) -- and so would have had
            # to learn the range refusal a second time. The refusal runs
            # after the parse has made every path borrow, before any array
            # is acquired, so it releases exactly those.
            from ._context._parse import scalar_arg_c

            decl, fmt, addr, conv = scalar_arg_c(
                pname,
                ptype,
                p.get("default") or "",
                fail=(
                    _coerce.held_release(paths=path_names) + " return NULL;"
                ).lstrip(),
            )
            decl_lines.append(decl)
            fmt_chars.append(fmt)
            addr_exprs.append(addr)
            if conv:
                conv_lines.append(conv)
            call_args.append(pname)

    # gh-240: split required vs optional. A param with a `default` is optional;
    # the `|` in the PyArg format goes before the first optional param. Optional
    # params must follow all required ones (the PyArg `|` rule == Python's
    # "no required parameter after a defaulted one"); validate and error clearly.
    # gh-2683: a scalar out param has no format char, so the params paired
    # with `fmt_chars` (and named in the kwlist) are the caller's alone.
    in_params = fn_input_params(params)
    fmt_str = _join_fmt_with_optional(fmt_chars, in_params)
    addr_str = ", ".join(addr_exprs)
    # gh-238: module functions are positional-OR-keyword. Each param name is a
    # kwarg (an array param's kwarg is its object), and the kwlist order matches
    # the fmt/addr order. Keyword *capability* is ~free when callers still pass
    # positionally; the keyword-match cost is paid only when keywords are used —
    # the right trade for the (often multi-param) function call site, which is
    # rarely the innermost loop. The per-sample hot path (step/steps) stays
    # positional-only.
    kwnames = "".join(f'"{p["name"]}", ' for p in in_params)
    # gh-353: a parse failure may have already converted some O& path args (and
    # FSConverter sets the target on success), so XDECREF every path object on
    # the parse-fail path before returning NULL. The multi-statement cleanup is
    # braced (the no-path form keeps the bare `return NULL;` — zero churn).
    parse_fail = (
        "        return NULL;"
        if not path_names
        else "    {\n"
        + "".join(f"        {_coerce.path_release(n)}\n" for n in path_names)
        + "        return NULL;\n    }"
    )
    # gh-2683: a function whose every param is an out has nothing to parse;
    # its binding is METH_NOARGS (`make_functions_ctx`), so only the out
    # locals are declared.
    parse = (
        [
            f'    if (!PyArg_ParseTupleAndKeywords(args, kwds, "{fmt_str}",',
            f"            _kwlist, {addr_str}))",
            parse_fail,
        ]
        if in_params
        else []
    )
    kwlist = (
        [f"    static char *_kwlist[] = {{{kwnames}NULL}};"]
        if in_params
        else []
    )
    lines = kwlist + decl_lines + parse + conv_lines + arr_acq
    # The final cleanup (emitted by callers AFTER the C call): array DECREFs +
    # path XDECREFs (gh-353 — the C side has copied the string by now).
    cleanup = "".join(
        f"    {_coerce.array_release(a, a in nullable_arrs)}\n"
        for a in arr_names
    ) + "".join(f"    {_coerce.path_release(n)}\n" for n in path_names)
    return "\n".join(lines) + "\n", ", ".join(call_args), cleanup


def _count_refusal(c_name: str, release: str, why: bool = False) -> str:
    """The raise ``check_return`` adds to a self-sizing output (gh-1704).

    A function that sizes its own output returns the COUNT it wrote, so the
    status ``check_return`` reads is that count: 0 is the one value it has for
    "refused", because a real output is never empty. Without this the binding
    trimmed the allocation to zero and returned it -- a refusal that reads as a
    valid, empty result. Same exception and wording shape as the status form
    (gh-363), so one key raises one way -- and, under ``why = true``, the
    same reason carriage (gh-1706).
    """
    return (
        "    if (_n == 0) {\n"
        f"        {release}\n"
        + reason_raise_c(
            "PyErr_SetString(PyExc_RuntimeError,\n"
            f'    "{c_name} failed (returned 0)");\n',
            WHY_LOCAL if why else "",
        )
        + "        return NULL;\n"
        "    }\n"
    )


def _why_unreadable(fn_name: str) -> str:
    """Why ``why = true`` is refused without a refusal to carry (gh-1706).

    The reason is read only where the binding raises, and only
    ``check_return`` makes it raise. Accepted anywhere else the key would be
    passed to C and read by nobody -- gh-1232's silent key, again.
    """
    return (
        f"function '{fn_name}' declares why = true, but nothing in its "
        "binding raises.\n"
        "  The reason a C function writes to `const char **why` is raised "
        "when it\n"
        "  refuses, and only check_return makes the binding raise: a "
        "non-zero status,\n"
        "  or a zero count from a variable_output function. Add "
        "check_return = true,\n"
        "  or drop why."
    )


def status_errors_why_not(fn: dict) -> str:
    """Why a function's ``status_errors`` table cannot be generated, or ``""``.

    gh-1614: the gh-1418 table, read on the one function shape that has a
    status to read -- ``check_return`` on a function whose return IS the
    status. The binding switches on that status before its generic raise,
    so a row names the exception for one code (``DP_ERR_INVALID`` ->
    ``ValueError``, ``DP_ERR_MEMORY`` -> ``MemoryError``) and a code with no
    row keeps the ``check_return`` error. Anywhere else the rows would be
    recorded and read by nobody -- gh-1232's silent key -- so they are
    refused, and the rows themselves by the rules a borrow's table obeys
    (`_borrow.rows_why_not`).

    Examples
    --------
    >>> status_errors_why_not({"name": "f", "return_type": "int",
    ...     "check_return": True,
    ...     "status_errors": [{"status": "E_BAD", "error": "ValueError"}]})
    ''
    >>> status_errors_why_not({"name": "f", "return_type": "int",
    ...     "status_errors": [{"status": "E_BAD", "error": "ValueError"}]}
    ...     ).splitlines()[0]
    "function 'f' declares status_errors, but its binding never reads a status."
    """
    rows = _borrow.status_rows(fn)
    if not rows:
        return ""
    name = str(fn.get("name", "<function>"))
    if (
        not truthy(fn.get("check_return"))
        or fn.get("out_type")
        or (fn.get("result_fields"))
    ):
        return (
            f"function '{name}' declares status_errors, but its binding "
            "never reads a status.\n"
            "  The rows map the non-zero status a check_return function "
            "returns to an\n"
            "  exception. Add check_return = true on a function whose return "
            "is that status,\n"
            "  or drop status_errors. A self-sizing output's refusal is a "
            "zero count, which\n"
            "  has no status to tell apart."
        )
    return _borrow.rows_why_not(
        rows, f"function '{name}'", _borrow.message_slots(fn)
    )


#: The `_CTYPE_META` kinds a scalar out param may have (gh-2683): a value
#: the binding declares as a zeroed local and converts with its ``to_py``.
#: A ``const char *`` is absent on purpose -- the pointer the C would write
#: has no owner jm could name, so who frees it is not a question jm can
#: answer for the author.
_SCALAR_OUT_KINDS = ("int", "float", "complex")


def scalar_out_why_not(fn: dict) -> str:
    """Why a module function's scalar ``out`` params cannot be bound, or ``""``.

    gh-2683. A scalar param with ``out = true`` is an OUTPUT: the prototype
    takes ``T *name``, Python does not pass it, and the binding returns its
    value -- alone for one, a tuple in declared order for several. Refused,
    each at load where the row can still be named:

    - an out param that is not a plain scalar (an enum, a ``path``,
      ``bytes``, a capsule, a string) or that declares a ``default``: none
      of them has one value the binding could declare and hand back.
    - a function that also returns an allocated output (``out_type``,
      ``result_fields``, ``variable_output``): the Python result is that
      output, so the out values would have nowhere to go.
    - a non-void return without ``check_return = true``: the C return
      would be the Python result as well, and dropping it in silence is
      gh-1232's failure. ``check_return`` consumes an int status and raises
      on a non-zero one before the outs are returned.

    Examples
    --------
    >>> ok = {"name": "f", "return_type": "int", "check_return": True,
    ...       "params": [{"name": "n", "type": "int", "out": True}]}
    >>> scalar_out_why_not(ok)
    ''
    >>> bad = dict(ok, check_return=False)
    >>> scalar_out_why_not(bad).splitlines()[0]
    "function 'f' declares out param 'n' and returns 'int'."
    """
    from ._types import param_scalar_out

    name = str(fn.get("name", "<function>"))
    outs = [p for p in fn.get("params") or [] if param_scalar_out(p)]
    if not outs:
        return ""
    for p in outs:
        pname, ptype = p.get("name", "?"), str(p.get("type", ""))
        meta = _CTYPE_META.get(ptype)
        what = ""
        if p.get("enum"):
            what = "an enum"
        elif p.get("capsule"):
            what = "a capsule"
        elif p.get("default") not in (None, ""):
            what = "a param with a default"
        elif meta is None or meta.get("kind") not in _SCALAR_OUT_KINDS:
            what = f"a {ptype!r} param"
        if what:
            return (
                f"function '{name}' declares out = true on {what} "
                f"('{pname}').\n"
                "  A scalar out param is a value the C function writes "
                "through a pointer and the\n"
                "  binding returns, so it must be a plain integer, real or "
                "complex C scalar with\n"
                "  no default. Declare it as one, or drop out = true."
            )
    first = outs[0].get("name", "?")
    shape = next(
        (
            k
            for k in ("out_type", "result_fields", "variable_output")
            if is_set(fn, k)
        ),
        "",
    )
    if shape:
        return (
            f"function '{name}' declares out param '{first}' and {shape}.\n"
            f"  The Python result is the output {shape} allocates, so the "
            "out values would\n"
            "  have nowhere to go. Return them as that output, or drop "
            "out = true."
        )
    ret = str(fn.get("return_type") or "void")
    if ret != "void" and not truthy(fn.get("check_return")):
        return (
            f"function '{name}' declares out param '{first}' and returns "
            f"'{ret}'.\n"
            "  A function with scalar out params returns them to Python, so "
            "its C return\n"
            "  would be dropped. Declare check_return = true to raise on a "
            "non-zero status,\n"
            "  or make the function void."
        )
    return ""


def _out_length_keys(fn: dict) -> dict:
    """What a function's allocated output reads its length from (gh-1888).

    The keys :func:`_outbuf.length` takes, as this face reads them: a
    ``result_fields`` function's records are sized in their own branch --
    by ``out_size`` when declared (gh-2205), else ``max_results`` -- and
    read no ``out_type``. Of an array output ``out_size`` is the length:
    a variable-output result's capacity (gh-335), and a fixed one's
    exact length (gh-3081) -- which a fixed output never read before, so
    a function with two array params had no way to declare it but a
    ``[n]`` parameter, and fell to the first array's guess.
    """
    if not fn.get("out_type") or fn.get("result_fields"):
        return {}
    return {
        "out_type": str(fn["out_type"]),
        "out_size": str(fn.get("out_size", "")),
    }


def out_length_why_not(fn: dict) -> str:
    """Why a function's allocated output has no length, or ``""``.

    gh-1888: ``_outbuf.length_why_not`` over the row, read as this face
    reads it. ``jm function`` asks before it writes anything -- ``apply``
    replays through it, and ``status`` runs ``apply`` -- and the binding
    asks again before it renders, so every face meets one refusal.

    Examples
    --------
    >>> out_length_why_not({"name": "f", "out_type": "float[n]",
    ...     "params": [{"name": "n", "type": "size_t"}]})
    ''
    >>> out_length_why_not({"name": "f", "out_type": "float",
    ...     "params": [{"name": "n", "type": "size_t"}]}).split(",")[0]
    "function 'f' returns a fresh out_type 'float'"
    >>> out_length_why_not({"name": "f", "result_fields": [{"name": "a"}],
    ...     "out_size": "x_len", "max_results_param": "n"}).split(":")[0]
    "function 'f' declares both out_size and max_results_param"
    """
    # gh-2205: a list of records has ONE capacity. `max_results_param` names
    # the param the C reads it from, so jm passes none and allocates that
    # many; `out_size` is the count jm allocates and hands the C. Both, and
    # the buffer would be sized one way while the C is told another.
    if (
        fn.get("result_fields")
        and fn.get("out_size")
        and fn.get("max_results_param")
    ):
        return (
            f"function '{fn.get('name', '<function>')}' declares both "
            "out_size and max_results_param: two capacities for one list of "
            "records.\n"
            "  max_results_param names the param the C reads its capacity "
            "from; out_size is the\n"
            "  count jm allocates and hands it. Keep one."
        )
    keys = _out_length_keys(fn)
    if not keys:
        return ""
    return _outbuf.length_why_not(
        f"function '{fn.get('name', '<function>')}'",
        list(fn.get("params") or []),
        variable_output=truthy(fn.get("variable_output")),
        **keys,
    )


def out_guess_why_not(fn: dict) -> str:
    """Why a function's output length would be guessed, or ``""``.

    gh-3081: ``_outbuf.guess_why_not`` over the row, read as this face
    reads it (:func:`_out_length_keys`) -- the one question the manifest
    loader asks of every module function, so ``apply`` refuses a row
    before it renders anything. :func:`out_length_why_not` asks it too,
    through ``_outbuf.length_why_not``.

    Examples
    --------
    >>> a = {"name": "a", "type": "float[]"}
    >>> b = {"name": "b", "type": "float[]"}
    >>> out_guess_why_not({"name": "f", "out_type": "float",
    ...                    "params": [a, b]}).splitlines()[0]
    "function 'f' takes 2 array parameters (a, b), and none of them"
    >>> out_guess_why_not({"name": "f", "out_type": "float",
    ...                    "out_size": "a_len", "params": [a, b]})
    ''
    """
    keys = _out_length_keys(fn)
    if not keys:
        return ""
    return _outbuf.guess_why_not(
        f"function '{fn.get('name', '<function>')}'",
        list(fn.get("params") or []),
        variable_output=truthy(fn.get("variable_output")),
        **keys,
    )


def _out_length(fn: dict) -> str:
    """The C length of a function's allocated output, or the refusal."""
    why = out_length_why_not(fn)
    if why:
        raise Refusal(why)
    return _outbuf.length(list(fn.get("params") or []), **_out_length_keys(fn))


def _status_cases(
    fn_name: str, c_name: str, params: list[dict], rows: list[dict], why: bool
) -> str:
    """The ``switch`` a declared table puts ahead of the generic raise.

    Empty without rows, so a function that declares none is byte-identical
    to what it was before gh-1614. Rows and their raises are the borrow
    table's own emitter (`_borrow.status_cases_c`).
    """
    slots = _borrow.message_slots({"name": fn_name, "params": params})
    return _borrow.status_switch_c(
        rows, c_name, slots, WHY_LOCAL if why else ""
    )


def _why_decl(why: bool) -> str:
    """The ``_why`` local's declaration line, ahead of the call (gh-1706)."""
    return f"    {WHY_DECL}\n" if why else ""


def _why_call_arg(why: bool) -> str:
    """The trailing ``&_why`` argument, after every other one (gh-1706).

    Appended LAST, matching `WHY_C_PARAM`'s place in the prototype.
    """
    return f", {WHY_C_ARG}" if why else ""


def _check_return_unreadable(fn_name: str, return_type: str) -> str:
    """Why ``check_return`` is refused on an output shape that drops the
    return (gh-1704): the key was accepted there and read by nobody, which is
    gh-1232's silent-key failure one level down."""
    return (
        f"function '{fn_name}' declares check_return = true, but its output "
        f"shape never reads the C return ('{return_type}').\n"
        "  check_return raises when a status is non-zero, or -- for a "
        "variable_output\n"
        "  function that returns the count it wrote -- when that count is 0. "
        "A void\n"
        "  variable_output, or a caller-sized out_type, has neither. Return "
        "the count\n"
        "  (size_t) with variable_output, or drop check_return."
    )


def _outs_return_c(params: list[dict]) -> str:
    """The binding's return of a function's scalar out params (gh-2683).

    The value itself for one out, a tuple of them in declared order for
    several, each converted by its type's ``to_py`` -- the conversion a
    scalar return already uses. A function with none returns ``None``, which
    is what every branch that reaches here returned before.

    Examples
    --------
    >>> _outs_return_c([{"name": "x", "type": "int"}])
    '    Py_RETURN_NONE;'
    >>> print(_outs_return_c([{"name": "n", "type": "int", "out": True}]))
        return PyLong_FromLong((long)n);
    """
    outs = [p for p in params if param_scalar_out(p)]
    if not outs:
        return "    Py_RETURN_NONE;"
    conv = [_CTYPE_META[p["type"]]["to_py"](p["name"]) for p in outs]
    if len(outs) == 1:
        return f"    return {conv[0]};"
    lines = [
        f"    PyObject *_jm_outs = PyTuple_New({len(outs)});",
        "    if (!_jm_outs) { return NULL; }",
    ]
    for i, c in enumerate(conv):
        lines += [
            f"    PyObject *_jm_out{i} = {c};",
            f"    if (!_jm_out{i}) {{ Py_DECREF(_jm_outs); return NULL; }}",
            f"    PyTuple_SET_ITEM(_jm_outs, {i}, _jm_out{i});",
        ]
    return "\n".join(lines + ["    return _jm_outs;"])


def _py_wrapper_for_function(
    fn_name: str,
    params: list[dict],
    return_type: str,
    out_type: str = "",
    result_fields: list[dict] | None = None,
    max_results_param: str = "",
    max_results: int = 64,
    variable_output: bool = False,
    out_size: str = "",
    check_return: bool = False,
    # gh-1706: the C function takes a trailing `const char **why`, and a
    # refusal raises the sentence it wrote there.
    why: bool = False,
    # gh-1614: `status_errors` rows -- a status -> exception table.
    status_errors: "list[dict] | None" = None,
    # gh-1026: the `[[enum]]` registry, so a bad choice can be refused by
    # NAMING the choices — the wording a method parameter for the same enum
    # has had since gh-1021, and this face had not.
    enums: "dict[str, list[str]] | None" = None,
    *,
    c_name: str,
    record_sid: str = "",
) -> str:
    """Generate a _bind_<fn_name> Python wrapper for a module-level C function.

    The C function is declared in <module>_core.h as *c_name*, the
    function's C symbol (``_csym.stem``, gh-1591); *fn_name* is its
    manifest name, which names the static ``_bind_<fn_name>`` binder.

    out_type: if set, allocates a 1-D ndarray of this type and passes it
    after the array args, before scalars. Its length is `_outbuf.length`'s:
    the `[n]` of ``"T[n]"``, else the first array param's length; a row
    with neither is refused (gh-1888).

    result_fields: if set, calls C with a ``PyMem_Malloc``'d array of
    structs, builds and returns list[tuple] from the fields. max_results_param names
    an existing param that already carries the capacity (already embedded in
    call_args, so it is not passed again); when empty (the common case),
    fn_c_decl appended a bare trailing `size_t max_results` param instead, so
    the wrapper passes the capacity for it: `out_size` when declared
    (gh-2205), else the literal `max_results` value.

    record_sid: when set (gh-2755), the function returns ONE record -- the
    ``return_type`` struct by value -- built into the structseq whose
    descriptor and type are ``<record_sid>_desc`` / ``_type``. The tail is
    a single-record method's, from the same `_record` emitters, and
    ``result_fields`` names its columns.
    """
    result_fields = result_fields or []
    ret_meta = _CTYPE_META.get(return_type)
    # gh-1888: the row as `out_length_why_not` reads it, for each branch
    # below that allocates the output.
    _out_row = {
        "name": fn_name,
        "params": params,
        "out_type": out_type,
        "out_size": out_size,
        "variable_output": variable_output,
        "result_fields": result_fields,
        "max_results_param": max_results_param,
    }
    if why and (not check_return or result_fields):
        raise ValueError(_why_unreadable(fn_name))
    status_errors = status_errors or []
    _status_err = status_errors_why_not(
        {
            "name": fn_name,
            "params": params,
            "check_return": check_return,
            "out_type": out_type,
            "result_fields": result_fields,
            "status_errors": status_errors,
        }
    )
    if _status_err:
        raise Refusal(_status_err)
    # gh-2683: scalar out params, refused here too for a row that did not
    # come through `load` (the same check `_config.load` makes).
    _out_err = scalar_out_why_not(
        {
            "name": fn_name,
            "params": params,
            "return_type": return_type,
            "check_return": check_return,
            "out_type": out_type,
            "result_fields": result_fields,
            "variable_output": variable_output,
        }
    )
    if _out_err:
        raise Refusal(_out_err)

    if params:
        parse_block, call_args, cleanup = _build_params_parse(params, enums)
        # Positional-or-keyword (gh-238): the binding takes kwds and parses with
        # PyArg_ParseTupleAndKeywords. A no-param function stays METH_NOARGS,
        # and so does one whose every param is an out (gh-2683).
        py_args = (
            "PyObject *args, PyObject *kwds"
            if fn_input_params(params)
            else "PyObject *Py_UNUSED(args)"
        )
    else:
        parse_block = ""
        call_args = ""
        cleanup = ""
        py_args = "PyObject *Py_UNUSED(args)"

    if record_sid:
        # gh-2755: ONE record, returned by value -- the single-record
        # method's shape (gh-244). The C call runs before `cleanup` releases
        # what it reads (gh-1490's order), and the type is made here only
        # when module init has not made it already.
        _cleanup_inline = cleanup.replace("\n    ", " ").strip()
        ret_line = (
            _record.ensure_type_c(record_sid, _cleanup_inline)
            + f"    {return_type} _r = {c_name}({call_args});\n"
            + cleanup
            + _record.build_c(record_sid, result_fields).rstrip("\n")
        )
    elif result_fields:
        # Build list-of-tuples from struct array. gh-598: fields convert
        # through _CTYPE_META's to_py (the shared record_tuple_build), not a
        # second format-char table that fell back to a cast-less "i".
        _bv = record_tuple_build(result_fields, "_results[_i]")
        _rt_disp = return_type
        _cleanup_inline = cleanup.replace("\n    ", " ").strip()
        _cap_why = out_length_why_not(_out_row)
        if _cap_why:
            raise Refusal(_cap_why)
        # max_results_param names an existing param already in call_args (the
        # C signature has no extra trailing param for it); otherwise fn_c_decl
        # appended a bare `size_t max_results`, so the call passes the count.
        if max_results_param:
            _max_expr = f"(size_t){max_results_param}"
            _call = f"{c_name}({call_args}, _results)"
        else:
            # gh-2205: `out_size`, the function face's capacity -- a C
            # expression over its params -- sizes the records and is what the
            # C is told, as it sizes a `variable_output` array. Undeclared,
            # the fixed `max_results` stands, and a call due more than that
            # returns the first `max_results`.
            _max_expr = out_size or str(max_results)
            _call = (
                f"{c_name}({call_args}, _results, _max)"
                if call_args
                else f"{c_name}(_results, _max)"
            )
        # gh-1710: `_max` may be the caller's int. `_max * sizeof` below
        # wrapped for a large one, so malloc returned a SHORT buffer the
        # callee then filled `_max` records into; bounded before the product.
        #
        # gh-2205: through `PyMem_Malloc` / `PyMem_Free`, the method face's
        # records buffer (gh-2184). An `out_size` of `x_len` asks for 0
        # records on an empty input, and `malloc(0)` may return NULL -- a
        # MemoryError for an empty call -- where `PyMem_Malloc(0)` returns a
        # distinct non-NULL pointer by contract.
        ret_line = (
            _coerce.output_size_c(
                "_max",
                _max_expr,
                fn_name,
                _cleanup_inline,
                ctype="size_t",
                limit=f"(PY_SSIZE_T_MAX / sizeof({_rt_disp}))",
            )
            + f"    {_rt_disp} *_results ="
            f" ({_rt_disp} *)PyMem_Malloc(_max * sizeof({_rt_disp}));\n"
            f"    if (!_results) {{{_cleanup_inline} return PyErr_NoMemory(); }}\n"
            f"    size_t _n = {_call};\n"
            f"{cleanup}"
            # gh-1716: `_n` records were read from a buffer of `_max`.
            + _coerce.returned_count_c(
                "_n", "_max", fn_name, "PyMem_Free(_results);"
            )
            + "    PyObject *_lst = PyList_New((Py_ssize_t)_n);\n"
            "    if (!_lst) { PyMem_Free(_results); return NULL; }\n"
            f"    for (size_t _i = 0; _i < _n; _i++) {{\n"
            f"        PyObject *_tup = Py_BuildValue({_bv});\n"
            "        if (!_tup) {"
            " PyMem_Free(_results); Py_DECREF(_lst); return NULL; }\n"
            f"        PyList_SET_ITEM(_lst, (Py_ssize_t)_i, _tup);\n"
            f"    }}\n"
            f"    PyMem_Free(_results);\n"
            f"    return _lst;"
        )
    elif variable_output and out_type == "str":
        # gh-1180: the text sibling of the branch below. A module function
        # could TAKE a string (`const char *`) and had no way to give one
        # back, so a pair of inverse conversions read asymmetrically — the
        # parse direction natural, the render direction handing back a uint8
        # buffer the caller decodes itself.
        #
        # Same allocate-call-trim shape as the ndarray case, and deliberately
        # so: jm sizes the buffer from `out_size`, the C function writes into
        # `char *out` and returns the used length, and the wrapper builds the
        # `str`. The caller allocates nothing, which is what makes this the
        # issue's option 2 rather than its option 1 — a `char[]` out-param
        # would have made the caller pass a buffer it cannot read as text.
        #
        # `char` is deliberately NOT added to `_CTYPE_META`: that would make
        # it a legal scalar type everywhere and silently retire the hint that
        # steers `char` to `int8_t` for its platform-dependent signedness.
        # This is one output shape, not a new type.
        #
        # gh-1888: `out_size`, else the first array's length -- refused
        # when neither answers, where this allocated one character.
        len_expr = _out_length(_out_row)
        _call_with_out = f"{call_args}, _buf" if call_args else "_buf"
        _call_with_out += _why_call_arg(why)
        _cleanup_inline = cleanup.replace("\n    ", " ").strip()
        # A `void` function cannot say how much it wrote, and NUL-hunting a
        # buffer the callee may not have terminated is a read past the end
        # waiting to happen. Refuse rather than guess.
        if not (ret_meta and ret_meta.get("kind") == "int"):
            raise ValueError(
                f"function '{fn_name}' declares out_type = \"str\" but "
                f"returns '{return_type}'.\n"
                "  A string output needs its LENGTH back, so the function "
                "must return a size_t\n"
                "  (or another integer) giving the number of characters "
                "written. Without it\n"
                "  jm would have to hunt for a NUL the callee may never have "
                "written."
            )
        # gh-1710: `_cap + 1` below wraps to 0 for a SIZE_MAX `out_size`,
        # so the bound is checked before the allocation, not after.
        ret_line = (
            _coerce.output_size_c(
                "_cap",
                len_expr,
                fn_name,
                _cleanup_inline,
                ctype="size_t",
                limit="PY_SSIZE_T_MAX",
            )
            # gh-2205: the function face allocates through one primitive.
            + f"    char *_buf = (char *)PyMem_Malloc(_cap + 1);\n"
            f"    if (!_buf) {{{_cleanup_inline} return PyErr_NoMemory(); }}\n"
            + _why_decl(why)
            + f"    size_t _n = (size_t){c_name}({_call_with_out});\n"
            f"{cleanup}"
            + (
                _count_refusal(c_name, "PyMem_Free(_buf);", why)
                if check_return
                else ""
            )
            # gh-1716: a count past `_cap` was clamped here, silently --
            # hiding a kernel that had already written past the buffer.
            + _coerce.returned_count_c(
                "_n", "_cap", fn_name, "PyMem_Free(_buf);"
            )
            + "    PyObject *_s = PyUnicode_FromStringAndSize(_buf, "
            "(Py_ssize_t)_n);\n"
            "    PyMem_Free(_buf);\n"
            "    return _s;"
        )
    elif variable_output and out_type:
        # #318: stateless self-sizing output — the function allocates its own
        # 1-D output (no caller buffer, no cached instance buffer). Its length
        # is `out_size` (a verbatim-C expr over the args + array `<name>_len`s,
        # e.g. "wfm_rrc_ntaps(sps, span)" or "x_len * factor"), or the first
        # array param's length. `out` is appended LAST to the call. If the fn
        # reports a size_t count, trim to it (the runtime-sized shape); a void
        # fn returns the full allocation. Keeps a `rrc_taps(...) -> ndarray`
        # zero-Python (the helper used to allocate internally in hand-Python).
        _base_ctype, _ = parse_out_type(out_type)
        out_npy = _CTYPE_TO_NPY[_base_ctype]
        out_disp = _base_ctype
        # gh-1888: `out_size`, else `[n]`, else the first array's length --
        # refused when none answers, where this allocated one element.
        len_expr = _out_length(_out_row)
        _out_ptr = f"({out_disp} *)PyArray_DATA((PyArrayObject *)_out)"
        _call_with_out = f"{call_args}, {_out_ptr}" if call_args else _out_ptr
        _call_with_out += _why_call_arg(why)
        _cleanup_inline = cleanup.replace("\n    ", " ").strip()
        _trim = bool(ret_meta) and ret_meta.get("kind") == "int"
        # gh-1710: `out_size` is a size_t the callee computes, often from
        # caller input; cast straight to npy_intp it wrapped negative.
        _alloc = (
            _coerce.output_size_c("_dim", len_expr, fn_name, _cleanup_inline)
            + f"    PyObject *_out ="
            f" PyArray_EMPTY(1, &_dim, {out_npy}, 0);\n"
            f"    if (!_out) {{{_cleanup_inline} return NULL; }}\n"
        )
        if check_return and not _trim:
            raise ValueError(_check_return_unreadable(fn_name, return_type))
        if _trim:
            ret_line = (
                _alloc
                + _why_decl(why)
                + f"    size_t _n = (size_t){c_name}({_call_with_out});\n"
                + cleanup
                + (
                    _count_refusal(c_name, "Py_DECREF(_out);", why)
                    if check_return
                    else ""
                )
                # gh-1716: `_n` becomes the dimension of a `_dim` buffer.
                + _coerce.returned_count_c(
                    "_n", "_dim", fn_name, "Py_DECREF(_out);"
                )
                + "    PyArray_DIMS((PyArrayObject *)_out)[0] ="
                " (npy_intp)_n;\n"
                "    return _out;"
            )
        else:
            ret_line = (
                _alloc
                + f"    {c_name}({_call_with_out});\n"
                + cleanup
                + "    return _out;"
            )
    elif out_type:
        if check_return:
            raise ValueError(_check_return_unreadable(fn_name, return_type))
        # Allocate output array, insert after array args, before scalars.
        # out_type may carry a [param_name] suffix naming the scalar that
        # holds the output length (e.g. "float64[M]").
        _base_ctype, _ = parse_out_type(out_type)
        out_npy = _CTYPE_TO_NPY[_base_ctype]
        out_disp = _base_ctype
        # gh-1888: the `[n]` the row names, else the first array's length.
        # A scalar-only function allocated ONE element here, and a kernel
        # filling the `n` it was called with wrote past it.
        len_expr = _out_length(_out_row)
        # call_args is: arr_ptr, arr_len, [more_arr_ptr, arr_len,] scalar1, ...
        # Insert `out` after the last (ptr, len) pair.
        _arr_count = sum(1 for p in params if is_array_param_type(p["type"]))
        _arr_args = call_args.split(", ")
        # Each array expands to 2 args; scalars are single.
        _insert_idx = _arr_count * 2
        _parts_before = ", ".join(_arr_args[:_insert_idx])
        _parts_after = ", ".join(_arr_args[_insert_idx:])
        _sep_before = ", " if _parts_before else ""
        _sep_after = ", " if _parts_after else ""
        _call_with_out = (
            f"{_parts_before}{_sep_before}"
            f"({out_disp} *)PyArray_DATA"
            f"((PyArrayObject *)_out){_sep_after}{_parts_after}"
        )
        _cleanup_inline = cleanup.replace("\n    ", " ").strip()
        # gh-1710: a `[M]` length is the caller's unsigned int, parsed with
        # a format that does not range-check, so it is bounded here too.
        ret_line = (
            _coerce.output_size_c("_dim", len_expr, fn_name, _cleanup_inline)
            + f"    PyObject *_out ="
            f" PyArray_EMPTY(1, &_dim, {out_npy}, 0);\n"
            f"    if (!_out) {{{_cleanup_inline} return NULL; }}\n"
            f"    {c_name}({_call_with_out});\n"
            f"{cleanup}"
            f"    return _out;"
        )
    elif check_return:
        # gh-363: the C function reports an int status (0 = success); raise on a
        # non-zero result instead of returning it, so the Python surface is a
        # "succeeds or raises" None — the module-function analog of the handle
        # generator's `close_returns`. Covers both a failed primitive and a
        # NULL/neg sentinel the C fn returns on an open/alloc failure. Capture
        # the rc first, run any array/path cleanup, then check + raise.
        _rt_disp = return_type
        _args = f"{call_args}, " if call_args else ""
        _call = (
            f"{c_name}({_args}{WHY_C_ARG})"
            if why
            else f"{c_name}({call_args})"
        )
        ret_line = (
            _why_decl(why) + f"    {_rt_disp} _rc = {_call};\n"
            f"{cleanup}"
            f"    if (_rc != 0) {{\n"
            + _status_cases(fn_name, c_name, params, status_errors, why)
            + reason_raise_c(
                "PyErr_Format(PyExc_RuntimeError,\n"
                f'    "{c_name} failed (rc=%d)", (int)_rc);\n',
                WHY_LOCAL if why else "",
            )
            + "        return NULL;\n"
            "    }\n"
            # gh-2683: the outs, once the status said they were written.
             + _outs_return_c(params)
        )
    elif ret_meta:
        # Everything in `cleanup` releases something the C call is still
        # READING, so it runs after the call: capture the result into a temp,
        # clean up, then convert + return -- the order every other branch
        # here already has.
        #
        # gh-353 found this for a `path` arg (a PyBytes borrow the call reads)
        # and fixed that case alone, on the premise that array cleanup order
        # is immaterial. It is not (gh-1490): when the caller's array needs a
        # cast or is not contiguous, PyArray_FROM_OTF returns a TEMPORARY that
        # holds the only reference, and a Py_DECREF before the call frees the
        # very buffer the call reads -- an access violation on Windows, a
        # silent wrong answer on Linux. With no cleanup at all (scalar-only
        # params) the one-line form is kept, so that output is unchanged.
        if cleanup:
            _rt_disp = return_type
            ret_line = (
                f"    {_rt_disp} _r = {c_name}({call_args});\n"
                f"{cleanup}"
                f"    return {ret_meta['to_py']('_r')};"
            )
        else:
            ret_expr = ret_meta["to_py"](f"{c_name}({call_args})")
            ret_line = f"    return {ret_expr};"
    else:
        call_line = (
            f"    {c_name}({call_args});" if params else f"    {c_name}();"
        )
        ret_line = call_line + f"\n{cleanup}" + _outs_return_c(params)

    return (
        f"static PyObject *\n"
        f"_bind_{fn_name}(PyObject *self, {py_args})\n"
        f"{{\n"
        f"    (void)self;\n" + parse_block + f"{ret_line}\n" + "}\n"
    )


def _functions_enums_used(
    functions: list[dict],
) -> list[str]:
    """Ordered, de-duplicated enum names referenced by any function param.

    gh-353: a module function's enum arg carries ``{enum: "<name>"}`` (mirrors
    the handle convention). The ``_ext.c`` emits the per-enum tables + the
    shared ``_enumfind`` helper only for the enums actually referenced, so an
    enum-free module renders byte-identical output (no helper, no tables).
    """
    seen: list[str] = []
    for fn in functions:
        for p in fn.get("params", []):
            e = p.get("enum")
            if e and e not in seen:
                seen.append(e)
    return seen


def _render_function_enum_tables(
    functions: list[dict], enums: dict[str, list[str]]
) -> str:
    """Emit the per-enum ``_enum_<name>[]`` tables + the shared ``_enumfind``
    for the enums a module's functions reference (gh-353).

    One emitter with every other face (gh-1026): the same lookup body and the
    same "order is the C int" table layout, over the enums this module's
    functions reference.

    A function parameter is only ever looked up, never decoded -- no
    module function returns an enum -- so no enum gets the ``_name``
    reverse lookup here (gh-1748)."""
    from . import _enumc

    return _enumc.render_tables(
        _functions_enums_used(functions), enums, decoded=[]
    )


def make_functions_ctx(
    module: str,
    Module: str,
    functions: list[dict],
    enums: "dict[str, list[str]] | None" = None,
    doc_blocks: "dict | None" = None,
    *,
    owner: "INC.Owner",
    module_tp: str = "<<module_tp>>",
) -> dict:
    """Return template context keys for module-level Python wrapper functions.

    Returns keys consumed by render_module_ext_aggregator:
      function_wrappers  — static _bind_<fn> functions (inserted after header)
      module_methods_def — static PyMethodDef array block, or ''
      module_m_methods   — '{module}_module_methods' or 'NULL'
      function_enum_tables — the _enumfind helper + per-enum tables (gh-353),
                             or '' when no function param uses an enum
      function_uses_enum — True when any function param references an enum (the
                           ext.c then also #includes <string.h> for strcmp)
      record_registrations — a `_record.RecordReg` per function returning
                           one record (gh-2755), for the aggregator's
                           ``PyInit_`` to create and publish

    *module_tp* is the package the module's types are imported from, which
    qualifies a returned record's type name (`_record.qualified_name`).

    The module-level table is named ``{module}_module_methods`` (not
    ``{Module}_methods``) so it never collides with an object's own
    ``{Component}_methods`` table when the module shares a name with one of
    its objects (the collocated case, e.g. ``jm module fft`` +
    ``jm object fft --module fft``): both end up in the same translation unit
    via the aggregator's ``#include``.
    """
    if not functions:
        return {
            "function_wrappers": "",
            "module_methods_def": "",
            "module_m_methods": "NULL",
            "function_enum_tables": "",
            "function_uses_enum": False,
            "record_registrations": [],
        }
    # gh-643: the runtime doc derives from the same module-header block the
    # .pyi derives from, through the same renderer. Local imports: _stubs and
    # _docstring are leaves relative to this module, but importing _stubs at
    # module scope would put _render into the _object/_stubs import cycle.
    from ._context._parse import _build_ml_doc
    from ._docstring import (
        authored_doc_lines,
        authored_param_docs,
        name_summary,
        render_runtime_doc,
    )
    from ._stubs import fn_out_returns, fn_py_surface

    wrappers: list[str] = []
    entries: list[str] = []
    for fn in functions:
        name = fn["name"]
        # gh-1591: the function's C symbol -- its manifest name through the
        # project's stem -- which the header block and the call both name.
        c_name = CSYM.stem(owner, name)
        params = list(fn.get("params", []))
        return_type = fn.get("return_type", "void")
        # gh-643: was `fn.get("doc", f"{name}.")` — the manifest override or a
        # name stub, so `help(kaiser_window)` never saw the C @brief, let alone
        # params/returns/examples, while the .pyi beside it carried all of it
        # (gh-384). The manifest `doc` stays the summary override; it is passed
        # to the renderer rather than replacing it.
        _blk = (doc_blocks or {}).get(c_name)
        # gh-1493: the manifest `doc` and each param's, as written -- the stub
        # beside this renders from the same inputs (`_stubs._fn_stub`).
        _pdocs = authored_param_docs(fn)
        if _blk is None and not _pdocs:
            # No header block: keep the historical one-liner. `_fn_stub`
            # collapses to a one-liner here too, so rendering the section
            # skeleton would *introduce* a divergence rather than close one —
            # the runtime would carry `Parameters`/`Input.` placeholders the
            # stub beside it does not. Undocumented functions are unchanged.
            # gh-1292: the stub's spelling, from the one helper both use.
            doc = _build_ml_doc(
                authored_doc_lines(fn.get("doc", "")) or [name_summary(name)]
            )
        else:
            _ret_ann, _py_params, _ = fn_py_surface(fn, enums)
            doc = _build_ml_doc(
                render_runtime_doc(
                    _blk,
                    name,
                    _py_params,
                    _ret_ann,
                    authored_doc=fn.get("doc", ""),
                    param_docs=_pdocs,
                    # gh-2683: the out params the result is, as the stub
                    # beside this names them.
                    ret_fields=fn_out_returns(fn),
                )
            )
        # gh-238: a function with params is positional-or-keyword
        # (METH_VARARGS | METH_KEYWORDS); a no-param function stays METH_NOARGS.
        # The kw-capable binding has the 3-arg PyCFunctionWithKeywords signature,
        # so cast it through `(void *)` in the table (jm's convention; silences
        # -Wcast-function-type). A function whose params are all outs takes
        # no argument, so it is METH_NOARGS too (gh-2683).
        if fn_input_params(params):
            flags = "METH_VARARGS | METH_KEYWORDS"
            fn_ref = f"(PyCFunction)(void *)_bind_{name}"
        else:
            flags = "METH_NOARGS"
            fn_ref = f"_bind_{name}"
        # gh-2755: a function returning ONE record gets the descriptor a
        # single-record method gets, from the same `_record` emitters, above
        # its wrapper; the aggregator creates and publishes the type.
        record_sid = ""
        if _record.is_record(fn):
            record_sid = f"{_record.FUNCTION_RECORD_PREFIX}_{name}"
            _flds = _record.fields(fn, doc_blocks)
            wrappers.append(
                _record.descriptor_c(
                    record_sid,
                    _record.qualified_name(fn, module_tp),
                    _record.type_doc(fn, _flds),
                    _flds,
                ).rstrip("\n")
            )
        wrappers.append(
            _py_wrapper_for_function(
                name,
                params,
                return_type,
                out_type=fn.get("out_type", ""),
                result_fields=fn.get("result_fields", []),
                max_results_param=fn.get("max_results_param", ""),
                max_results=int(fn.get("max_results", 64)),
                variable_output=truthy(fn.get("variable_output")),
                out_size=fn.get("out_size", ""),
                check_return=truthy(fn.get("check_return")),
                why=truthy(fn.get("why")),
                status_errors=_borrow.status_rows(fn),
                enums=enums,
                c_name=c_name,
                record_sid=record_sid,
            )
        )
        # `doc` is already a C string literal (escaped, possibly multi-line) —
        # it used to be interpolated bare into `"{doc}"`, so a quote or a
        # newline in a manifest `doc` produced a module that did not compile.
        # That is gh-633's class of bug, on the one surface it had not reached.
        entries.append(f'    {{"{name}", {fn_ref}, {flags},\n     {doc}}},')
    entries.append("    {NULL, NULL, 0, NULL}")
    array_body = "\n".join(entries)
    methods_def = (
        f"static PyMethodDef {module}_module_methods[] = "
        f"{{\n{array_body}\n}};\n\n"
    )
    # gh-353: when a function param references a [[enum]], emit the SSOT
    # _enumfind helper + per-enum tables BEFORE the _bind_ wrappers (which
    # call _enumfind). Enum-free modules get an empty string (no churn).
    enums_used = _functions_enums_used(functions)
    enum_tables = (
        _render_function_enum_tables(functions, enums or {})
        if enums_used
        else ""
    )
    return {
        "function_wrappers": "\n".join(wrappers),
        "module_methods_def": methods_def,
        "module_m_methods": f"{module}_module_methods",
        "function_enum_tables": enum_tables,
        "function_uses_enum": bool(enums_used),
        "record_registrations": _record.function_registrations(
            functions, doc_blocks
        ),
    }


def record_registration_c(
    registrations: "list[_record.RecordReg]",
    seen: "dict[str, _record.RecordReg] | None" = None,
    imports: "dict[str, _record.RecordImport] | None" = None,
) -> "tuple[list[str], list[str]]":
    """``(type_ready_lines, add_object_lines)`` for a component's records.

    gh-1264. *registrations* comes from :func:`_record.registrations` — one
    entry per ``single = true`` method's structseq. Shared by every
    ``PyInit_`` assembly site (the standalone template's ctx and both
    module-init assemblers below) so the create-then-register shape is
    written once rather than three times drifting apart.

    The type-ready half runs BEFORE the module object exists (creating a
    type needs no module); the add-object half runs after, so a caller
    splices the first into its `PyType_Ready` block and the second into its
    `PyModule_AddObject` block, the same two-phase split every other jm-owned
    type already goes through. `PyStructSequence_NewType` returns an owned
    new reference (unlike the static `PyTypeObject`s beside it, which need an
    explicit `Py_INCREF` before `AddObject` "steals" one) — passed straight
    to `PyModule_AddObject`, and `Py_DECREF`'d only if THAT call fails, since
    on success ownership has already transferred to the module.

    *seen* is the public-name namespace of the extension module being
    assembled (gh-1268). A module aggregator threads ONE dict through every
    component so a name claimed by an object is not claimed again by its
    view — the second claim aliases the first type object instead, since
    ``PyModule_AddObject`` steals its reference and a second call under the
    same key frees the first type out from under the wrapper still pointing
    at it. Passing ``None`` starts a fresh namespace, which is what a
    standalone object's own ``PyInit_`` wants: its `.so` is its own module.

    *imports* (`_config.record_imports`, gh-3157) names the records another
    module of the project defines. Such a type is imported instead of
    created and then published here as well, so both modules hold ONE class
    under the name.

    Raises
    ------
    ValueError
        Via :func:`_record.resolve`, when two records claim one name with
        different shapes.
    """
    ns = {} if seen is None else seen
    ready: list[str] = []
    add: list[str] = []
    for reg in registrations:
        sid, name = reg.sid, reg.name
        alias = _record.resolve(reg, ns)
        if alias is not None:
            # gh-1268: the module already publishes this record. Point this
            # wrapper's static at that one type rather than registering a
            # second under the same key. Both statics are borrowed aliases
            # of the reference the module dict owns, so this adds no
            # refcount and the lazy in-wrapper fallback (a NULL check) never
            # fires again.
            ready.append(
                f"    {sid}_type = {alias.sid}_type;"
                f"  /* {name}: one public name, one type */"
            )
            continue
        shared = (imports or {}).get(name)
        ready.append(
            _record.import_type_c(sid, name, len(reg.shape), shared.extension)
            if shared
            else f"    if (!{sid}_type) {{\n"
            f"        {sid}_type = PyStructSequence_NewType(&{sid}_desc);\n"
            f"        if (!{sid}_type) return NULL;\n"
            f"    }}"
        )
        add.append(
            f'    if (PyModule_AddObject(m, "{name}",'
            f" (PyObject *){sid}_type) < 0) {{\n"
            f"        Py_DECREF({sid}_type);\n"
            f"        Py_DECREF(m);\n"
            f"        return NULL;\n"
            f"    }}"
        )
    return ready, add


_FRAGMENT_FILE_HEADER = """\
/*
 * <<module>>_ext_<<frag_id>>.c — <<Component>> type for the <<module>> module.
 *
 * Included by <<module>>_ext.c (the module aggregator).
<<fragment_ownership>>
 * Do NOT compile this file directly — only <<module>>_ext.c is compiled.
 */
"""

#: The line that says what `apply` will do to this file (gh-1448).
#:
#: It was one fixed sentence -- "Hand-patches to this file are preserved"
#: -- rendered into EVERY fragment. Once `fragment = "generated"` exists
#: that sentence is false for an owned file: apply overwrites it, and a
#: file promising otherwise costs its reader their work.
_FRAGMENT_OWNERSHIP = {
    "sacred": " * Hand-patches to this file are preserved across jm commands.",
    "generated": (
        " * jm regenerates this file on every apply; do not edit it.\n"
        " * Hand-written code belongs in"
        " <<module>>_ext_<<frag_id>>_extra.c."
    ),
}

#: The MACHINE-READ half of an owned fragment's header: one short line,
#: kept apart from the sentence a person reads.
#:
#: It records STATE, which the manifest key alone cannot: "about to be
#: adopted" and "adopted last month" carry the same key. A file with this
#: token was produced by an owned render, so a difference from today's
#: render is jm's own drift and `apply` overwrites it. A file without it
#: has never been rendered whole under the key -- the first adoption --
#: and its body may be hand-written, so `apply` guards that transition.
#:
#: Why a token and not the sentence: clang-format reflows comments, and
#: this is the fourth detector today to read formatted C (`_norm_unit`,
#: the literal collapse and the `out=` guard each broke on GNU layout).
#: One short line has nothing to reflow.
#:
#: Why it NAMES ITS FILE: new objects are made by copying a neighbour's
#: fragment. A copied owned file carries a token naming the neighbour, so
#: it reads as un-adopted and the first-adoption guard still applies --
#: otherwise copy-paste would be a second road around it.
#:
#: gh-1489: the same token marks the scaffolded Python test, in the one
#: comment syntax Python has. The `#` form is anchored to a whole line: a
#: test that merely MENTIONS the token in a string or a docstring is not
#: evidence that jm rendered it.
OWNED_TOKEN_RE = re.compile(
    r"/\*\s*jm:generated\s+(\S+?)\s*\*/|^#\s*jm:generated\s+(\S+)\s*$",
    re.MULTILINE,
)

#: The sentence a person reads under the token in a scaffolded Python file
#: -- the test (gh-1489) and the benchmark (gh-1528) -- the `.py`
#: counterpart of `_FRAGMENT_OWNERSHIP["generated"]`.
OWNED_SCAFFOLD_NOTE = (
    "# jm regenerates this file on apply while the line above is here.\n"
    "# To make it yours, delete that line: jm then never writes it again.\n"
)

#: gh-1589: the note under the token in the two packaging templates,
#: ``cmake/<pkg>.pc.in`` and ``cmake/<pkg>-config.cmake.in``. CMake's
#: configure step copies comments into the INSTALLED ``.pc`` and
#: ``-config.cmake``, so the sentence has to be true in both places: it
#: names the project's template, not "this file".
OWNED_PACKAGING_NOTE = (
    "# just-makeit regenerates the project's cmake/ template of this file on\n"
    "# apply while the line above is there; deleting that line there makes\n"
    "# the template the project's own.\n"
)


def owned_token(filename: str) -> str:
    """The token an owned render writes for *filename*.

    A C comment for a C file, a ``#`` line for a Python one (gh-1489) and
    for a CMake ``.in`` template, which pkg-config and CMake both read as a
    comment (gh-1589).

    >>> owned_token("m_ext_a.c")
    '/* jm:generated m_ext_a.c */'
    >>> owned_token("test_gain.py")
    '# jm:generated test_gain.py'
    >>> owned_token("demo.pc.in")
    '# jm:generated demo.pc.in'
    """
    if filename.endswith((".py", ".in")):
        return f"# jm:generated {filename}"
    return f"/* jm:generated {filename} */"


def owned_scaffold(
    text: str, filename: str, note: str = OWNED_SCAFFOLD_NOTE
) -> str:
    """*text*, a scaffolded Python file, born owned by jm.

    The scaffolded test (gh-1489) and benchmark (gh-1528) both construct
    the object, so both go stale the moment its constructor changes. The
    token leads the file, then `OWNED_SCAFFOLD_NOTE`. While the token names
    this file, `apply` renders it whole -- so a constructor that gains a
    parameter reaches it instead of leaving it calling the old one.
    Deleting the token hands the file to its author for good.

    >>> print(owned_scaffold("import unittest\\n", "test_g.py"), end="")
    # jm:generated test_g.py
    # jm regenerates this file on apply while the line above is here.
    # To make it yours, delete that line: jm then never writes it again.
    import unittest
    """
    return owned_token(filename) + "\n" + note + text


def owned_packaging(text: str, filename: str) -> str:
    """*text*, a packaging template, born owned by jm (gh-1589).

    ``cmake/<pkg>.pc.in`` and ``cmake/<pkg>-config.cmake.in`` hold no
    authored content -- every value arrives through a CMake variable the
    root CMakeLists sets -- so jm renders them whole on apply while the
    token names the file, and a fix to either reaches every project.

    >>> print(owned_packaging("Name: d\\n", "d.pc.in"), end="")
    # jm:generated d.pc.in
    # just-makeit regenerates the project's cmake/ template of this file on
    # apply while the line above is there; deleting that line there makes
    # the template the project's own.
    Name: d
    """
    return owned_scaffold(text, filename, OWNED_PACKAGING_NOTE)


def is_owned_render(text: str, filename: str) -> bool:
    """True when *text* was produced by an owned render of *filename*.

    A token naming a DIFFERENT file does not count: that is a neighbour's
    header carried over by copy-paste, not evidence of adoption.

    Examples
    --------
    >>> is_owned_render(owned_token("m_ext_a.c") + "\\n", "m_ext_a.c")
    True
    >>> is_owned_render(owned_token("m_ext_b.c") + "\\n", "m_ext_a.c")
    False
    >>> is_owned_render("/*\\n * m_ext_a.c\\n */\\n", "m_ext_a.c")
    False

    The Python form counts only as a whole line (gh-1489):

    >>> is_owned_render(owned_token("test_g.py") + "\\n", "test_g.py")
    True
    >>> is_owned_render('x = "# jm:generated test_g.py"\\n', "test_g.py")
    False
    """
    return any(
        (m.group(1) or m.group(2)) == filename
        for m in OWNED_TOKEN_RE.finditer(text)
    )


def render_module_ext_fragment(comp_ctx: dict) -> str:
    """Render the per-object section for one fragment file.

    The returned text is the content of ``<module>_ext_<frag_id>.c``: a brief
    warning header followed by the full ``COMPONENT_TYPE_SECTION`` for the
    object.  It contains no Python.h include (the aggregator provides it).
    ``frag_id`` is the object's component name, or a view's lowercased
    class_name (gh-504); it defaults to ``component`` for any caller that
    predates views.
    """
    ctx = {
        "frag_id": comp_ctx.get("frag_id", comp_ctx["component"]),
        **comp_ctx,
    }
    _kind = comp_ctx.get("fragment_kind", "sacred")
    ctx["fragment_ownership"] = render(
        _FRAGMENT_OWNERSHIP.get(_kind, _FRAGMENT_OWNERSHIP["sacred"]), ctx
    )
    header = render(_FRAGMENT_FILE_HEADER, ctx)
    if _kind == "generated":
        _fname = INC.fragment_name(ctx["module"], ctx["frag_id"])
        header = owned_token(_fname) + "\n" + header
    return header + render_type_section(ctx)


def render_module_ext_aggregator(
    module: str,
    comp_ctxs: list[dict],
    functions: list[dict] = (),
    extra_files: "set[str] | frozenset[str]" = frozenset(),
    extra_types: "list[str] | None" = None,
    enums: "dict[str, list[str]] | None" = None,
    module_doc_c: str = "",
    fn_doc_blocks: "dict | None" = None,
    procglobal: str = "",
    layout: "dict | None" = None,
    *,
    owner: "INC.Owner",
    module_tp: str = "<<module_tp>>",
) -> str:
    """Render the thin aggregator ``<module>_ext.c``.

    The aggregator #includes each per-object fragment in order, then defines
    the module-level PyModuleDef and PyInit_.  It is always overwritten on
    regeneration; hand-written code belongs in the fragment files or in
    never-touched ``*_extra.c`` files.

    Parameters
    ----------
    extra_files : set of str
        Basenames of ``*_extra.c`` files that exist on disk (e.g.
        ``{"filter_ext_fir_extra.c", "filter_ext_extra.c"}``).
        Per-object extras are included immediately after their fragment;
        the per-module extra is included after all fragments.
        jm never creates or modifies these files.
    extra_types : list of str, optional
        Names of hand-written CPython types declared in ``*_extra.c`` files
        that should be registered in ``PyInit_<module>``.  For each name
        ``T``, jm emits ``PyType_Ready(&TType)`` and
        ``PyModule_AddObject(m, "T", (PyObject *)&TType)``.
    """
    mp = C.module_paths(module)
    leaf = mp.leaf
    module_id = module
    module = mp.cname
    Module = "".join(w.title() for w in module.split("_"))
    object_list = ", ".join(ctx["Component"] for ctx in comp_ctxs)
    fn_ctx = make_functions_ctx(
        module,
        Module,
        list(functions),
        enums,
        fn_doc_blocks,
        owner=owner,
        module_tp=module_tp,
    )
    has_module_fns = bool(functions)
    module_core_include = (
        f'#include "{INC.core_include(module, owner)}"\n'
        if has_module_fns
        else ""
    )
    header_ctx = {
        # gh-1583: the project's header layout (`_incpath.ctx_slots`);
        # render() refuses the header without it.
        **(layout or {}),
        "module": module,
        "Module": Module,
        "object_list": object_list,
        "module_core_include": module_core_include,
        # gh-353: an enum param's _enumfind uses strcmp.
        "module_extra_includes": (
            "#include <string.h>\n" if fn_ctx.get("function_uses_enum") else ""
        ),
    }
    parts = [render(MODULE_EXT_C_HEADER, header_ctx)]
    # Replace the "Objects: ..." comment to clarify this is the aggregator.
    parts[0] = parts[0].replace(
        f" * Objects: {object_list}",
        f" * Objects: {object_list}\n"
        f" * GENERATED — do not hand-edit. Patches belong in the _ext_<obj>.c fragments.",
    )
    # gh-862: the prologue comes FIRST, before any fragment, because that is
    # the whole point of it — a declaration included after its callers is not
    # available to them. It is the only hook here that is not "extra"; the
    # other two exist so hand-written types survive regeneration, while this
    # one exists so two fragments in the same module can share a helper
    # without one of them having to include the other.
    include_parts: list[str] = []
    prologue = f"{module}_ext_prologue.c"
    if prologue in extra_files:
        include_parts.append(
            f'#include "{prologue}"  /* hand-written — jm never modifies */'
        )
    # Include each per-object fragment, then its per-object extra if present.
    for ctx in comp_ctxs:
        # gh-504: a view's fragment is keyed on its frag_id, not the shared
        # parent component; real objects have frag_id == component.
        comp = ctx.get("frag_id", ctx["component"])
        # gh-1997: the object's `extra_methods` prototypes go HERE, above the
        # fragment, rather than in it: a sacred fragment is never rendered
        # whole, so its table could name a function it had no declaration
        # for. `PyObject *` is the only type they use, so nothing the
        # fragment defines is needed first.
        protos = ctx.get("extra_method_protos", "")
        if protos:
            include_parts.append(protos.strip("\n"))
        include_parts.append(f'#include "{INC.fragment_name(module, comp)}"')
        obj_extra = f"{module}_ext_{comp}_extra.c"
        # ...and a declared row includes the file whether or not it is
        # written yet (gh-1516's rule): its function is defined nowhere else.
        if obj_extra in extra_files or protos:
            include_parts.append(
                f'#include "{obj_extra}"  /* hand-written — jm never modifies */'
            )
    # Per-module extra goes after all fragments.
    mod_extra = f"{module}_ext_extra.c"
    if mod_extra in extra_files:
        include_parts.append(
            f'#include "{mod_extra}"  /* hand-written — jm never modifies */'
        )
    parts.append("\n" + "\n".join(include_parts) + "\n")
    if fn_ctx.get("function_enum_tables"):
        parts.append("\n" + fn_ctx["function_enum_tables"] + "\n")
    if fn_ctx["function_wrappers"]:
        parts.append("\n" + fn_ctx["function_wrappers"] + "\n")
    _extra_types = extra_types or []
    type_ready_lines: list[str] = []
    add_object_calls_lines: list[str] = []
    # gh-1268: ONE public-name namespace for the whole module, not one per
    # component, so a view and its parent sharing a record_name publish one
    # type object rather than two, the second of which frees the first.
    _rec_seen: dict[str, _record.RecordReg] = {}
    # gh-3157: the records another module of the project defines.
    _rec_imports = C.record_imports(INC.manifest(owner), module_id)
    # gh-2344: one Python name per enum for the whole module. Two objects
    # that index the same [[enum]] each carry its table, but only the first
    # publishes it -- a second would overwrite the same attribute.
    _enum_pub = _enumc.module_publication(
        ctx.get("enum_publish_entries") or [] for ctx in comp_ctxs
    )
    for ctx in comp_ctxs:
        type_ready_lines.append(
            f"    if (PyType_Ready(&{ctx['ComponentW']}Type) < 0) return NULL;"
        )
        # gh-203: a streamable object also readies its iterator type.
        if ctx.get("stream_module_ready"):
            type_ready_lines.append(ctx["stream_module_ready"])
        # gh-1264: a single=true method's structseq, created and registered
        # here instead of lazily inside the method (which never told the
        # module it existed).
        _rec_ready, _rec_add = record_registration_c(
            ctx.get("record_registrations") or [], _rec_seen, _rec_imports
        )
        type_ready_lines += _rec_ready
        C_ = ctx["Component"]
        CW_ = ctx["ComponentW"]
        add_object_calls_lines += [
            f"    Py_INCREF(&{CW_}Type);",
            f'    if (PyModule_AddObject(m, "{C_}", (PyObject *)&{CW_}Type) < 0) {{',
            f"        Py_DECREF(&{CW_}Type); Py_DECREF(m); return NULL;",
            "    }",
        ]
        add_object_calls_lines += _rec_add
    # gh-2755: a module function's record, in the same namespace -- a
    # function returning a record a method also returns shares its type.
    _rec_ready, _rec_add = record_registration_c(
        fn_ctx["record_registrations"], _rec_seen, _rec_imports
    )
    type_ready_lines += _rec_ready
    add_object_calls_lines += _rec_add
    type_ready_lines += [
        f"    if (PyType_Ready(&{et}Type) < 0) return NULL;"
        for et in _extra_types
    ]
    type_ready_checks = "\n".join(type_ready_lines)
    for et in _extra_types:
        add_object_calls_lines += [
            f"    Py_INCREF(&{et}Type);",
            f'    if (PyModule_AddObject(m, "{et}", (PyObject *)&{et}Type) < 0) {{',
            f"        Py_DECREF(&{et}Type); Py_DECREF(m); return NULL;",
            "    }",
        ]
    add_object_calls = "\n".join(add_object_calls_lines)
    footer_ctx = {
        "module": module,
        "module_leaf": leaf,
        "Module": Module,
        "type_ready_checks": type_ready_checks,
        "add_object_calls": add_object_calls,
        # gh-2344: the enum values the module publishes, one per name.
        "enum_publish": (
            "\n" + _enumc.publish_c(_enum_pub) if _enum_pub else ""
        ),
        # gh-645: m_doc. Defaulted here so no render path can leak a literal
        # <<module_doc_c>> into generated C; the caller passes the manifest
        # string when the module declares one.
        "module_doc_c": module_doc_c or f'"{Module} module."',
        # gh-1117: empty unless a linked core declares `process_global`, so
        # every existing project renders byte-identically.
        "procglobal": procglobal,
        **fn_ctx,
    }
    parts.append(render(MODULE_EXT_C_FOOTER, footer_ctx))
    return "".join(parts)
