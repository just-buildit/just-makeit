"""
_libwiring.py — which component cores reach the project's combined C library.

A generated project ships two combined C libraries built from the same
sources, ``lib<pkg>.so`` and ``lib<pkg>.a``, and a component contributes to
them only through an explicit line in the *root* ``CMakeLists.txt``::

    target_sources(<pkg>_lib PRIVATE $<TARGET_OBJECTS:<X>_core>)

Nothing about building the component implies that line. Its OBJECT library
compiles, the Python extension links it directly, the C test links it
directly, and the whole Python suite passes with the symbol in no shipped
library at all. The only observer is a C consumer, who gets ``undefined
reference`` — which is why gh-981 survived for as long as it did, and why
this file holds the **writer and the reader together**.

They are the same fact asked in two directions:

- :func:`cmake_core_wiring` — the one emitter (gh-981). Three copies of it
  used to exist and each shipped a different subset, so which of a project's
  cores reached which library came down to the order the generators ran in.
- :func:`unwired` — the one detector (gh-984). A project could not find out
  it was affected: ``jm status --check`` exited 0 over a tree whose
  components were in no library.

Both build the line through :func:`wiring_line`, so a detector that looks for
something the emitter does not write is not expressible here. Splitting them
across two modules is what would make that possible, and this bug class has
already cost one round of exactly that.
"""

from __future__ import annotations

from . import _textio

import re
from pathlib import Path
from typing import NamedTuple

from . import _config as C
from . import _incpath as INC
from . import _links as LK


COMPONENTS_SENTINEL = "# ── Components"
MODULES_SENTINEL = "# ── Modules"

# gh-988: the READERS tolerate leading whitespace; the writer and the stripper
# do not. That asymmetry is deliberate and it is the whole fix.
#
# A project may declare a core inside a conditional — indented, as cmake style
# requires — and doppler does. Anchored at column 1, `dangling` then reported
# the root's perfectly good wiring as naming a core that does not exist, and
# `apply` DELETED it: the exact failure gh-981 was filed about, caused by the
# fix for it.
#
# Reading generously is safe: a core found is one more thing that must be
# wired, and one fewer line that looks orphaned.
#
# `_WIRING` stays anchored at column 1, but honestly: that is defence in
# depth, NOT a behaviour. The stripper only ever removes a line whose core is
# unknown, so anchoring it changes no outcome that the reader has not already
# decided — measured, by widening it and watching every test stay green. It is
# kept because jm writes these lines only at column 1, so restricting deletion
# to lines shaped like jm's own bounds the blast radius if the reader is ever
# incomplete again. A test asserting it would be decoration; the property that
# earns a test is the reader finding everything, which two now pin.
# gh-1311: `OBJECT` in this pattern is LOAD-BEARING, not incidental spelling.
#
# A `header_only` component declares `add_library(<X>_core INTERFACE)` — it has
# no `.c` file, so an OBJECT library would be a hard CMake *configure* error.
# This detector therefore does not see it, and that is the correct answer
# rather than a gap: `$<TARGET_OBJECTS:>` on an INTERFACE target is a configure
# error too, so such a core MUST NOT be wired into `lib<pkg>.so`. Asked as
# *does this contribute an out-of-line symbol*, an INTERFACE library honestly
# answers no.
#
# So gh-1311 needed no change here at all, in either direction: `unwired` does
# not report a header-only core as missing, and `cmake_core_wiring` is not
# asked to emit a line for one. Widening this to `(OBJECT|INTERFACE)` would
# manufacture the bug — every header-only component would be reported unwired,
# and `apply` would "fix" it by writing a line that fails configure.
#
# Deriving the answer from the tree (gh-988) is what makes a new component
# KIND free here; a manifest table of which cores are wired would have needed
# a row for it.
#
# gh-1840: the generous readers match a command NAME in any case, because
# CMake does -- `ADD_LIBRARY(...)` is cmake-format's `command_case: upper`,
# and a reader blind to it called a declared core gone. The keywords
# (`OBJECT`, `PRIVATE`, `SHARED`) stay exact: CMake reads `object` as a
# source file name, not as the keyword.
_DECLARES_CORE = re.compile(
    r"^[ \t]*(?i:add_library)\(\s*(\w+)\s+OBJECT\b", re.M
)
_DECLARES_LIB = re.compile(
    r"^[ \t]*add_library\(\s*(\w+_lib(?:_static)?)\s", re.M
)
_WIRING = re.compile(
    r"^target_sources\((\w+) PRIVATE \$<TARGET_OBJECTS:(\w+)>\)", re.M
)
# The generous counterpart, for asking "does this core reach the library at
# all" (gh-988). Indentation allowed, because a conditional wiring block is
# what a platform-gated core looks like in a hand-written CMakeLists.
# gh-1338: whitespace RUNS, not a single space. A hand-written block aligns
# its arguments -- `target_sources(doppler_lib        PRIVATE ...)` -- and the
# generous reader existed precisely to see hand-written wiring, so matching
# only jm's own single-space spelling made it blind to the case it was added
# for. jm's writer still emits one space; this only widens what is READ.
_WIRING_ANY = re.compile(
    r"^[ \t]*(?i:target_sources)\(\s*(\w+)\s+PRIVATE\s+"
    r"\$<TARGET_OBJECTS:(\w+)>\s*\)",
    re.M,
)
# gh-991: `add_library(NAME SHARED|STATIC …)` — the other way objects reach a
# library, and the only way doppler's second library gets its two cores.
# MODULE is excluded on purpose (see `shipped_cores`): counting a Python
# extension would answer "shipped" for every core, forever.
_DECLARES_SHIPPED_LIB = re.compile(
    r"^[ \t]*(?i:add_library)\(\s*(\w+)\s+(?:SHARED|STATIC)\b([^)]*)\)",
    re.M,
)
_TARGET_OBJECTS = re.compile(r"\$<TARGET_OBJECTS:(\w+)>")


def wiring_line(target: str, core: str) -> str:
    """The one spelling of a combined-library wiring line.

    Every writer and every reader in jm goes through this. It is a
    one-line function on purpose: the emitter and the detector agreeing on
    the exact string is the entire property this module exists to hold.
    """
    return f"target_sources({target} PRIVATE $<TARGET_OBJECTS:{core}>)\n"


# ── Reading the tree ─────────────────────────────────────────────────────────


def object_libraries(text: str) -> list[str]:
    """The OBJECT libraries one CMake file's *text* declares, in order.

    The text form of :func:`component_core_libs`, for a caller holding a
    file's contents rather than its path -- `apply`'s gh-1840 refusal asks it
    of a component's CMakeLists before and after the rewrite it is about to
    make.

    Examples
    --------
    >>> object_libraries("add_library(a_core OBJECT a.c)\\n"
    ...                  "ADD_LIBRARY(\\n  helper\\n  OBJECT h.c)\\n"
    ...                  "add_library(a_iface INTERFACE)\\n")
    ['a_core', 'helper']
    """
    return _DECLARES_CORE.findall(text)


def with_hooks(cmakes: "list[Path]") -> "list[Path]":
    """*cmakes*, each followed by the ``<d>_extra.cmake`` hook beside it.

    gh-1840. Every CMakeLists jm renders under ``native/src/<d>/`` includes
    that hook (gh-1351), and it is where jm sends an author's own CMake --
    an OBJECT library included, since `apply` regenerates the CMakeLists
    around it. A reader that scanned only ``CMakeLists.txt`` did not see a
    core declared there: `status` reported its root wiring DANGLING, and
    `apply` DELETED that wiring as naming a core that is gone, while the
    project configured and linked it. cmake does not care which file
    declared a target, so neither may this module.

    The hook's name comes from :func:`_render.extra_cmake_name`, the one
    spelling the include is written from, and whether it exists is a fact
    about the directory -- the rule `_hollow` reads it by (gh-1432). So it
    is looked for beside a hand-written CMakeLists too, which includes it
    only if its author wrote the line; jm's own files always do.

    Parameters
    ----------
    cmakes : list of Path
        ``CMakeLists.txt`` files under ``native/``. The root file has no
        hook and is not passed.

    Returns
    -------
    list of Path
        The same files, in order, each followed by its hook when the hook
        is a file.
    """
    from ._render import extra_cmake_name

    out: list[Path] = []
    for cmake in cmakes:
        out.append(cmake)
        hook = cmake.parent / extra_cmake_name(cmake.parent.name)
        if LK.is_file(
            hook, LK.check("whether a path with_hooks asks about is there")
        ):
            out.append(hook)
    return out


def component_core_libs(
    root: Path, comp: str, owner: "INC.Owner | None" = None
) -> list[str]:
    """The OBJECT libraries ``native/src/<comp>/CMakeLists.txt`` declares.

    The root CMakeLists folds each of these into the project's combined C
    library, so this is what decides whether a component contributes any
    out-of-line symbol to ``lib<pkg>.a`` / ``.so`` at all.

    Derived from the component's own generated file rather than from the
    manifest (gh-981). A ``kind = "capsule"``/``"handle"``/``"composer"``
    module owns no core — its kernels live in a ``depends_on`` component —
    and a module whose leaf name is also one of its objects has that object's
    ``add_library`` in place of its own. Reading the file gets all three
    right without a table of which module kinds have a core, and covers a
    ``no_generate`` module's hand-written CMakeLists for free.

    Returns an empty list when the component has no CMakeLists (the `make`
    build backend, or a component not yet written).
    """
    path = INC.src_path(root, comp, owner) / "CMakeLists.txt"
    if not LK.exists(
        path,
        LK.check("whether a path component_core_libs asks about is there"),
    ):
        return []
    return object_libraries(path.read_text(encoding="utf-8"))


def declared_cores(root: Path) -> dict[str, str]:
    """Every ``<X>_core`` OBJECT library the project declares, mapped to the
    ``native/src`` directory that declares it.

    The whole-tree form of :func:`component_core_libs`, and the reason the
    detector needs no manifest: a component that exists on disk and builds a
    core is exactly what must reach a library, whether or not the manifest
    has caught up with it.
    """
    found: dict[str, str] = {}
    src = INC.src_root(root)
    if not LK.is_dir(
        src, LK.check("whether a path declared_cores asks about is there")
    ):
        return found
    # gh-988: every depth, not just `native/src/*/`. A hand-owned `c_dep` is
    # free to nest, and a core this misses is one whose correct wiring `apply`
    # DELETES — the same failure as the indented declaration, reached by a
    # different route. One level was never a decision, only the shape jm's own
    # scaffolds happen to have; deriving from the tree means asking the tree.
    #
    # gh-1840: and the `<d>_extra.cmake` hook beside each, where jm sends an
    # author's own OBJECT library.
    for cmake in with_hooks(
        sorted(
            LK.rglob(
                src,
                "CMakeLists.txt",
                why=LK.check("the CMakeLists that wire the cores"),
            )
        )
    ):
        text = cmake.read_text(encoding="utf-8")
        for core in _DECLARES_CORE.findall(text):
            found[core] = cmake.parent.relative_to(src).as_posix()
    return found


def shipped_cores(root: Path) -> set[str]:
    """Cores that reach *some* shared or static library the project builds.

    gh-991, and the fourth reader gap of the gh-988 family. Two assumptions
    were baked in and both are wrong for a real project:

    - **`<pkg>_lib{,_static}` are not the only libraries.** doppler builds a
      second pair, `doppler_stream{,_static}`, and two cores live there and
      nowhere else. They ship; the check called them unwired.
    - **``target_sources`` is not the only way to fold objects in.** Those two
      arrive as ``add_library(NAME SHARED $<TARGET_OBJECTS:X> …)`` arguments,
      which the wiring scan does not read at all.

    ``MODULE`` is deliberately excluded, and that exclusion is the whole
    reason this cannot simply be "any target": a Python extension is a
    ``MODULE``, every core is linked into one, and counting those would make
    the check answer "yes" for every component forever — which is precisely
    the gh-981 state, a symbol reachable from Python and from no C consumer.

    ``OBJECT`` is excluded for the same reason one step earlier: an OBJECT
    library is what is being *placed*, not somewhere to place it.
    """
    return {core for _, core in _shipped_pairs(root)}


def _shipped_pairs(root: Path) -> "set[tuple[str, str]]":
    """Every ``(library, core)`` folded in as an ``add_library(NAME
    SHARED|STATIC $<TARGET_OBJECTS:core> ...)`` argument (gh-991), in the
    root CMakeLists or any under ``native/``. :func:`shipped_cores` asks
    WHETHER a core ships; gh-1600's exclusivity rule asks WHICH library."""
    pairs: set[tuple[str, str]] = set()
    files = [root / "CMakeLists.txt"]
    if LK.is_dir(
        root / "native",
        LK.check("whether a path _shipped_pairs asks about is there"),
    ):
        files += with_hooks(
            sorted(
                LK.rglob(
                    (root / "native"),
                    "CMakeLists.txt",
                    why=LK.check("the CMakeLists that wire the cores"),
                )
            )
        )
    for path in files:
        if not LK.is_file(
            path, LK.check("whether a path _shipped_pairs asks about is there")
        ):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for m in _DECLARES_SHIPPED_LIB.finditer(text):
            pairs |= {
                (m.group(1), c) for c in _TARGET_OBJECTS.findall(m.group(2))
            }
    return pairs


def wired_pairs(root: Path) -> "set[tuple[str, str]]":
    """Every ``(target, core)`` the project wires, in ANY of its CMakeLists.

    gh-988's "read generously" scan, lifted out of :func:`unwired` so the
    writer can ask the same question. cmake does not care which file said a
    core reaches a library, so neither may this module: the detector has
    honoured that since gh-988 and the emitter had not, which is gh-1338.
    """
    pairs: set[tuple[str, str]] = set()
    files = [root / "CMakeLists.txt"]
    native = root / "native"
    if LK.is_dir(
        native, LK.check("whether a path wired_pairs asks about is there")
    ):
        # gh-1840: the hooks too -- a core folded in from one is wired.
        files += with_hooks(
            sorted(
                LK.rglob(
                    native,
                    "CMakeLists.txt",
                    why=LK.check("the CMakeLists that wire the cores"),
                )
            )
        )
    for path in files:
        if LK.is_file(
            path, LK.check("whether a path wired_pairs asks about is there")
        ):
            pairs |= set(_WIRING_ANY.findall(path.read_text(encoding="utf-8")))
    return pairs


def externally_wired(root: Path) -> "set[str]":
    """Cores some file OTHER than the root CMakeLists already wires.

    gh-1338. This is the precise predicate for *the project wires this
    itself, outside jm's block* -- and it is deliberately not "wired
    anywhere": a core wired only in the root is jm's own line, which the
    emitter must still own and re-emit.

    Why it matters. A component may declare its core inside a platform
    guard and fold it into both libraries there, which is what doppler does
    for a POSIX-only timing core -- specifically to keep the conditional out
    of the jm-managed region. jm then emitted its own UNGUARDED pair into the
    root, which is redundant where the guard holds and fatal where it does
    not: cmake resolves ``$<TARGET_OBJECTS:>`` at CONFIGURE time, so a
    missing target kills the whole generate step before anything compiles.

    Hand-guarding jm's pair is not available as a workaround -- the next
    `apply` re-emits the canonical unguarded pair and relocates the
    hand-written one, leaving both, and `status` then reports the file STALE
    until it is reverted.

    Note this reads the REAL tree, so it says nothing about whether the core
    *should* be wired -- only that the project has already said where. The
    "is it in a library at all" question stays :func:`unwired`'s.
    """
    root_cmake = root / "CMakeLists.txt"
    root_pairs: set[tuple[str, str]] = set()
    if LK.is_file(
        root_cmake,
        LK.check("whether a path externally_wired asks about is there"),
    ):
        root_pairs = set(
            _WIRING_ANY.findall(root_cmake.read_text(encoding="utf-8"))
        )
    return {core for _t, core in wired_pairs(root) - root_pairs}


def _is_project_core(lib: str) -> bool:
    """Whether a link item names one of the project's own cores."""
    return "::" not in lib and lib.endswith("_core")


#: A link item that is an object library's OBJECTS rather than a target.
_OBJECTS_ITEM = re.compile(r"^\s*\$<TARGET_OBJECTS:(\w+)>\s*$")


def _is_project_objects(lib: str, objects: "frozenset[str]") -> bool:
    """Whether a link item is object code this project builds.

    gh-1613: :func:`_is_project_core` recognised it by jm's ``_core`` naming
    alone, and doppler names one ``dp_interrupt_obj`` and links it as
    ``$<TARGET_OBJECTS:dp_interrupt_obj>``. Its objects reached
    ``libdoppler.so`` twice -- ``multiple definition of dp_interrupt_*`` --
    and the bare name on the archive is a target in no export set, a CMake
    GENERATE error. ``$<TARGET_OBJECTS:>`` can only name a target of this
    build, so it is always the project's; a bare name is, when the tree
    declares it (*objects*, from :func:`declared_cores`).
    """
    return (
        _is_project_core(lib)
        or bool(_OBJECTS_ITEM.match(lib))
        or lib in objects
    )


def combined_link_c(
    libs: "list[str]",
    header_only: bool,
    objects: "frozenset[str]" = frozenset(),
) -> str:
    """Restate a core's external libraries on both combined libraries.

    The root folds a core into ``lib<pkg>`` by its objects alone
    (:func:`wiring_line`), and ``$<TARGET_OBJECTS:>`` is objects, not a link
    edge: the core's ``extra_link_libs`` usage requirement is dropped on the
    floor (gh-1572). The shared library was then linked with those symbols
    undefined -- refused on macOS and Windows, accepted on Linux, where a C
    consumer of the ``.so`` failed instead -- and the archive's link
    interface did not carry them for its consumers either.

    The fix is doppler's, for the same shape with ``Threads::Threads``
    (doppler ``CMakeLists.txt``, "Threads::Threads is PUBLIC on the
    ARCHIVE"): restate the dependency on each library, ``PRIVATE`` on the
    shared one, which resolves it at link time, and ``PUBLIC`` on the
    archive, which cannot and must hand it to whoever links it. The
    installed config's ``find_dependency`` for the package that defines the
    target is the other half (``JM_FIND_DEPENDENCIES``, set in the root).

    Emitted into the COMPONENT's CMakeLists, beside the core's own link
    line, rather than into the root: that file is regenerated from the
    manifest, so the link follows the core when its ``extra_link_libs``
    change and leaves with it when it is removed, with no root line for
    ``remove`` or ``status`` to learn. CMake 3.13+ (the root requires 3.16)
    lets a directory link a target another directory declared.

    *libs* is the ``extra_link_libs`` list, never the core's full link
    line, which also names ``depends_on`` cores. Even so, an in-project core
    is dropped from it: ``extra_link_libs`` may name one (kitchen_sink's
    module links ``cjson_core``, a ``[project] c_deps`` OBJECT library). The
    root already folds its objects in, so the shared library would get them
    twice, and the archive would export a target that is in no export set --
    a CMake GENERATE error. A core is recognised by jm's own naming, the
    convention :func:`dep_core_libs` normalises to: an un-namespaced
    ``<x>_core``. An imported package target carries ``::``, and a bare
    library name (``m``, ``fftw3``) does not end in ``_core``.
    ``if(TARGET ...)`` because the ``make`` backend and a root predating the
    combined library declare none. A header-only core is never folded in
    (see ``_DECLARES_CORE``), so it needs nothing.

    Examples
    --------
    >>> print(combined_link_c(["doppler::doppler-static"], False), end="")
    ... # doctest: +ELLIPSIS
    if(TARGET ${PROJECT_NAME}_lib)
      target_link_libraries(${PROJECT_NAME}_lib PRIVATE
          doppler::doppler-static)
      target_include_directories(${PROJECT_NAME}_lib INTERFACE
    ...
    endif()
    if(TARGET ${PROJECT_NAME}_lib_static)
      target_link_libraries(${PROJECT_NAME}_lib_static PUBLIC
          doppler::doppler-static)
    endif()
    >>> combined_link_c([], False), combined_link_c(["x"], True)
    ('', '')
    >>> combined_link_c(["cjson_core"], False)
    ''
    >>> combined_link_c(["$<TARGET_OBJECTS:dp_obj>"], False)
    ''
    >>> combined_link_c(["dp_obj"], False, frozenset({"dp_obj"}))
    ''
    """
    libs = [lib for lib in libs if not _is_project_objects(lib, objects)]
    if not libs or header_only:
        return ""
    joined = "\n      ".join(libs)
    shared = (
        "if(TARGET ${PROJECT_NAME}_lib)\n"
        "  target_link_libraries(${PROJECT_NAME}_lib PRIVATE\n"
        f"      {joined})\n"
        + _compile_usage_c("${PROJECT_NAME}_lib", libs)
        + "endif()\n"
    )
    static = (
        "if(TARGET ${PROJECT_NAME}_lib_static)\n"
        "  target_link_libraries(${PROJECT_NAME}_lib_static PUBLIC\n"
        f"      {joined})\n"
        "endif()\n"
    )
    return shared + static


#: An imported target's name, and nothing else: no expression, variable,
#: path or flag (gh-1576).
_IMPORTED_TARGET = re.compile(r"[A-Za-z0-9_.+-]+(?:::[A-Za-z0-9_.+-]+)+")

#: The three properties that carry a target's COMPILE usage requirements --
#: what `$<COMPILE_ONLY:>` passes on. A dependency's header needs all three:
#: measured (gh-1576) with a header that `#error`s without its define, include
#: dirs alone failed, and definitions alone failed for a `pkg_check_modules`
#: target, which carries `-D` as an OPTION.
_COMPILE_USAGE = (
    ("target_include_directories", "INTERFACE_INCLUDE_DIRECTORIES"),
    ("target_compile_definitions", "INTERFACE_COMPILE_DEFINITIONS"),
    ("target_compile_options", "INTERFACE_COMPILE_OPTIONS"),
)


def _compile_usage_c(target: str, libs: "list[str]") -> str:
    """Hand *libs*' compile usage to *target*'s consumers, without the link.

    The shared library links a dependency PRIVATE: it resolves the symbols
    itself, and re-linking a static dependency into every consumer would
    risk a second copy of its state. But the project's own headers may
    include the dependency's, so a consumer compiling them needs its include
    dirs, definitions and options (gh-1576). ``$<COMPILE_ONLY:>`` is exactly
    this and needs CMake 3.27; the root requires 3.16, so it is spelled out
    per property. Measured in clean containers on CMake 3.16.3 and 3.28.3:
    identical to ``$<COMPILE_ONLY:>`` on every consumer face.

    Only an item that IS an imported-target name (``Ns::name``: a package's
    target, ``PkgConfig::X``) is read -- a full match, because
    ``extra_link_libs`` allows generator expressions, and
    ``$<$<PLATFORM_ID:Linux>:Ns::x>`` is empty elsewhere, which
    ``$<TARGET_EXISTS:>`` refuses just as it refuses a path. anything else in ``extra_link_libs`` is a
    library file, a ``${VAR}`` holding one, or a flag, none of which has
    usage requirements -- and a path inside ``$<TARGET_EXISTS:>`` is a hard
    configure error ("requires a non-empty valid target name"), measured on
    3.16 and 3.28. ``$<TARGET_EXISTS:>`` still guards the rest, for a
    ``::`` name the consumer never defines. The expressions are exported as
    written and evaluated on the consumer's machine, where
    ``find_dependency`` has defined the target, so nothing absolute reaches
    the export.

    Examples
    --------
    >>> _compile_usage_c("L", ["m", "${LIB}", "/p/libz.a", "-lfoo",
    ...                        "$<$<PLATFORM_ID:Linux>:x::y>"])
    ''
    >>> print(_compile_usage_c("L", ["x::y", "m"]), end="")
      target_include_directories(L INTERFACE
          $<$<TARGET_EXISTS:x::y>:$<TARGET_PROPERTY:x::y,INTERFACE_INCLUDE_DIRECTORIES>>)
      target_compile_definitions(L INTERFACE
          $<$<TARGET_EXISTS:x::y>:$<TARGET_PROPERTY:x::y,INTERFACE_COMPILE_DEFINITIONS>>)
      target_compile_options(L INTERFACE
          $<$<TARGET_EXISTS:x::y>:$<TARGET_PROPERTY:x::y,INTERFACE_COMPILE_OPTIONS>>)
    """
    libs = [lib for lib in libs if _IMPORTED_TARGET.fullmatch(lib)]
    if not libs:
        return ""
    return "".join(
        f"  {fn}({target} INTERFACE\n"
        + "\n".join(
            f"      $<$<TARGET_EXISTS:{lib}>:$<TARGET_PROPERTY:{lib},{prop}>>"
            for lib in libs
        )
        + ")\n"
        for fn, prop in _COMPILE_USAGE
    )


def lib_targets(cmake_text: str, pkg: str) -> list[str]:
    """The combined C library targets the root CMakeLists declares.

    Read back out of the file rather than assumed: the `make` build backend
    declares none, and a project scaffolded before the combined library
    existed has only some of them. A project that declares none has nothing
    for a core to be missing from, and every question here answers empty.
    """
    # gh-1600: exactly lib<pkg>'s two targets. `startswith(pkg)` also read an
    # ADDITIONAL library's `<pkg>_<name>_lib` as lib<pkg>, and every core jm
    # wires would then have been folded into it too -- the table of which
    # library a core belongs to is `[project.libraries]`, not the name.
    main = (f"{pkg}_lib", f"{pkg}_lib_static")
    return [t for t in _DECLARES_LIB.findall(cmake_text) if t in main]


def folded_pairs(root: Path) -> "set[tuple[str, str]]":
    """Every ``(library target, core)`` the project folds objects into, by
    either spelling: a ``target_sources`` line (:func:`wired_pairs`) or an
    ``add_library(NAME SHARED|STATIC $<TARGET_OBJECTS:x> ...)`` argument
    (gh-991, doppler's own). :func:`shipped_cores` asks the second spelling
    WHETHER; gh-1600's exclusivity rule needs WHICH library.
    """
    return wired_pairs(root) | _shipped_pairs(root)


#: jm's own wiring in the root: an ``add_subdirectory(native/src/X)`` and
#: the ``target_sources`` run jm writes directly beneath it. ``apply`` lifts
#: each whole block out of the replay and replaces the real one with it, and
#: gh-1600 subtracts the run from the project's claims on a core -- one
#: pattern, so what apply rewrites and what is excused as jm's cannot differ.
#:
#: Only ``<X>_core`` lines belong to the run, because they are the only ones
#: jm writes (:func:`dep_core_libs`, ``<comp>_core``, and a generated module's
#: own ``add_library``); a c_dep or a ``no_generate`` module gets a bare
#: ``add_subdirectory``. Any other target under it is the author's: widening
#: this would have apply DELETE that line, and excuse it from the refusal.
SUBDIR_BLOCK = re.compile(
    "^" + INC.SUBDIR_RE + r"[ \t]*\n"
    r"((?:^target_sources\(\w+ PRIVATE \$<TARGET_OBJECTS:\w+_core>\)"
    r"[ \t]*\n)*)",
    re.M,
)


def jm_blocks(text: str, cfg: dict) -> list:
    """The :data:`SUBDIR_BLOCK` matches in *text* that are jm's own wiring
    under *cfg* (`_incpath.jm_subdir`): every one-part path, as ever, and a
    deeper one only where jm puts a component's C now or put it at the last
    `apply` (gh-2459). A vendored ``native/src/third_party/x`` the author
    wires is not jm's, so nothing rewrites or excuses it."""
    return [
        m
        for m in SUBDIR_BLOCK.finditer(text)
        if INC.jm_subdir(m.group(1), cfg)
    ]


def strip_jm_blocks(text: str, cfg: dict) -> str:
    """*text* with each of :func:`jm_blocks` removed."""
    for m in reversed(jm_blocks(text, cfg)):
        text = text[: m.start()] + text[m.end() :]
    return text


def _jm_wired_pairs(root: Path) -> "set[tuple[str, str]]":
    """The ``(target, core)`` pairs jm's own root wiring states -- which the
    next `apply` rewrites, so they are not the project's claim on a core."""
    path = root / "CMakeLists.txt"
    if not LK.is_file(
        path, LK.check("whether a path _jm_wired_pairs asks about is there")
    ):
        return set()
    cfg = C.load(root)
    runs = "".join(
        m.group(2) for m in jm_blocks(path.read_text(encoding="utf-8"), cfg)
    )
    return set(_WIRING.findall(runs))


def library_cores(cfg: dict) -> "set[str]":
    """Every core an additional library (gh-1600) claims -- none of which jm
    folds into lib<pkg>."""
    if not (cfg.get("project") or {}).get("libraries"):
        return set()
    return {c for lib in C.project_libraries(cfg) for c in lib.cores}


def library_tree_errors(root: Path, cfg: dict) -> "list[str]":
    """What in the REAL tree stops ``[project.libraries]`` building (gh-1600).

    A library names OBJECT libraries by target, so each must be one the tree
    declares -- ``$<TARGET_OBJECTS:>`` on a missing target is a CMake
    configure error (gh-988). And a core belongs to ONE library: one the
    project also folds into lib<pkg> would put its objects in a consumer's
    link twice, so it is refused here rather than left to the linker.
    """
    libs = C.project_libraries(cfg)
    if not libs:
        return []
    pkg = C.project_name(cfg)
    declared = declared_cores(root)
    main = {f"{pkg}_lib", f"{pkg}_lib_static"}
    # jm's own lines are not counted: a core jm wired into lib<pkg> before it
    # was claimed is unwired by the very apply this runs in (the replay
    # skips claimed cores). Counting them refused that apply forever.
    folded = folded_pairs(root) - _jm_wired_pairs(root)
    out: "list[str]" = []
    for lib in libs:
        where = f"[project.libraries.{lib.name}]"
        for core in lib.cores:
            if core not in declared:
                out.append(
                    f"{where}: `{core}` is not an OBJECT library the tree"
                    " declares (add_library(<name> OBJECT ...) under"
                    " native/src)"
                )
            both = sorted(t for t, c in folded if c == core and t in main)
            if both:
                out.append(
                    f"{where}: `{core}` is also folded into "
                    + ", ".join(both)
                    + "; a core belongs to one library -- remove that"
                    " line, or drop it from this library"
                )
    return out


def _cmake_quote(text: str) -> str:
    return (
        '"'
        + text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
        + '"'
    )


def libraries_cmake(cfg: dict) -> str:
    """The ``[project.libraries]`` section of the managed install block.

    Each additional library's two targets, folded from its cores by
    ``add_library`` arguments (the spelling :func:`shipped_cores` and
    :func:`folded_pairs` read), linked PUBLIC to lib<pkg>'s matching form --
    the CMake face of its ``.pc``'s ``Requires: <pkg>``, and what lets a
    cross-library call resolve on Mach-O -- and appended to
    ``JM_LIBRARIES``, the one list every per-library packaging rule below
    runs over. A library that declares ``platforms`` does all of that only
    there. Empty for a project that declares none.
    """
    from . import _modplatforms

    pkg = C.project_name(cfg)
    out: "list[str]" = []
    for lib in C.project_libraries(cfg):
        objs = " ".join(f"$<TARGET_OBJECTS:{c}>" for c in lib.cores)
        body = (
            f"add_library({lib.target}_lib SHARED {objs})\n"
            f"add_library({lib.target}_lib_static STATIC {objs})\n"
            f"target_link_libraries({lib.target}_lib PUBLIC {pkg}_lib)\n"
            f"target_link_libraries({lib.target}_lib_static PUBLIC"
            f" {pkg}_lib_static)\n"
            f"set(JM_LIBRARY_{lib.target.upper()}_DESCRIPTION"
            f" {_cmake_quote(lib.description)})\n"
            f'list(APPEND JM_LIBRARIES "{lib.target}:{lib.name}")\n'
        )
        if lib.platforms:
            test = _modplatforms.platform_test(lib.platforms)
            body = (
                f"if({test})\n"
                + "".join(f"  {ln}\n" for ln in body.splitlines())
                + "endif()\n"
            )
        out.append(body)
    return "".join(out)


def dep_core_libs(depends_on: list) -> list[str]:
    """``<name>_core`` for every shipped entry of a ``depends_on``.

    gh-2954: a ``test_only`` entry is folded into no library by its
    dependent, whichever caller hands the raw list in.

    gh-130: a caller may write ``depends_on = ["lo_core"]`` or ``["lo"]`` and
    mean the same OBJECT library, so a trailing ``_core`` is stripped before
    it is re-appended rather than doubled into ``lo_core_core``.
    """
    return [
        f"{dep[:-5] if dep.endswith('_core') else dep}_core"
        for dep in C.dep_names(C.shipped_deps(depends_on))
    ]


# ── Writing it ───────────────────────────────────────────────────────────────


def section_order(cfg: dict) -> "dict[str, list[str]]":
    """The ``native/src`` directory of every block jm writes under each root
    sentinel, in the order every writer of the file lists them (gh-1985).

    - ``# ── Components``: the ``[project] c_deps`` first, then
      :func:`_config.object_order` newest first.
    - ``# ── Modules``: the generated modules newest first, in manifest
      order, then the ``no_generate`` ones oldest first.

    "Newest first" is not a choice made here. It is what `apply` has always
    written -- its replay put each block directly under its sentinel, in
    manifest order, and appended the two kinds it adds itself -- and it is
    kept so that no project in sync today is reported stale by the rule that
    fixes the adders. An adder inserted the same way but in the order its
    commands ran, which is why ``jm object q && jm object o`` in a split
    layout left `apply` something to rewrite.
    """
    gen, hand = [], []
    for mod in C.modules(cfg):
        cname = C.module_paths(mod).cname
        below = INC.src_below(cname, cfg)
        (hand if C.is_no_generate_module(cfg, mod) else gen).append(below)
    return {
        COMPONENTS_SENTINEL: [
            *C.c_deps(cfg),
            *(INC.src_below(o, cfg) for o in reversed(C.object_order(cfg))),
        ],
        MODULES_SENTINEL: [*reversed(gen), *hand],
    }


def order_sections(text: str, cfg: dict) -> str:
    """*text*, a root CMakeLists, with the blocks under each sentinel in
    :func:`section_order` (gh-1985).

    Each sentinel's run is the :data:`SUBDIR_BLOCK` s directly beneath its
    line -- where `apply` and :func:`splice_cmake_component` both put them.
    A block the order does not name (a hand-written one) keeps its place;
    the named ones are sorted among the places they hold. Nothing is added
    or dropped, so this is safe to run on any file, any number of times.

    >>> cfg = {"project": {}, "o": {}, "q": {}}
    >>> text = (
    ...     "# ── Components\\n"
    ...     "add_subdirectory(native/src/o)\\n"
    ...     "add_subdirectory(native/src/mine)\\n"
    ...     "add_subdirectory(native/src/q)\\n"
    ...     "# ──────────\\n"
    ... )
    >>> print(order_sections(text, cfg), end="")
    # ── Components
    add_subdirectory(native/src/q)
    add_subdirectory(native/src/mine)
    add_subdirectory(native/src/o)
    # ──────────
    """
    for sentinel, order in section_order(cfg).items():
        if sentinel not in text:
            continue
        start = text.index("\n", text.index(sentinel)) + 1
        run, end = [], start
        while (m := SUBDIR_BLOCK.match(text, end)) and INC.jm_subdir(
            m.group(1), cfg
        ):
            run.append(m)
            end = m.end()
        rank: dict[str, int] = {}
        for i, name in enumerate(order):
            rank.setdefault(name, i)
        named = iter(
            sorted(
                (m for m in run if m.group(1) in rank),
                key=lambda m: rank[m.group(1)],
            )
        )
        text = (
            text[:start]
            + "".join(
                (next(named) if m.group(1) in rank else m).group(0)
                for m in run
            )
            + text[end:]
        )
    return text


def cmake_core_wiring(
    cmake_text: str,
    pkg: str,
    cores: list[str],
    already_wired: "set[str] | None" = None,
) -> str:
    """``target_sources`` lines folding each core in *cores* into every
    combined C library target the root CMakeLists declares.

    Lines already present in *cmake_text* are skipped, so every caller is
    idempotent and a second generator touching the same component adds only
    what the first left out.

    gh-1338: *already_wired* is :func:`externally_wired` -- cores the project
    folds in from somewhere other than the root. jm emits nothing for those.
    Its line would duplicate the project's where the project's works, and
    would be a dangling ``$<TARGET_OBJECTS:>`` (a CONFIGURE error, not a link
    error) where the project's is inside a platform guard that is false.

    Default ``None`` rather than an empty set so a caller that cannot reach
    the tree keeps the old behaviour explicitly, instead of silently
    claiming nothing is externally wired.
    """
    skip = already_wired or set()
    lines = ""
    for core in cores:
        if core in skip:
            continue
        for target in lib_targets(cmake_text, pkg):
            line = wiring_line(target, core)
            if line not in cmake_text and line not in lines:
                lines += line
    return lines


def splice_cmake_component(
    root: Path,
    pkg: str,
    comp: str,
    cores: list[str],
    sentinel: str = COMPONENTS_SENTINEL,
    owner: "INC.Owner | None" = None,
    c_dep: bool = False,
) -> None:
    """Wire *comp* into the root CMakeLists: ``add_subdirectory`` under
    *sentinel*, and :func:`cmake_core_wiring` for *cores* directly beneath it.

    The two halves are independent — a module named after one of its objects
    may already have the ``add_subdirectory`` from the ``jm module`` step
    while its ``target_sources`` lines are still missing — so each is checked
    on its own.

    Keeping the wiring adjacent to the ``add_subdirectory`` is what lets
    :data:`SUBDIR_BLOCK` lift the whole block as a unit when it
    reconciles a real project against a fresh replay.

    gh-1985: the block lands where `apply` puts it -- :func:`order_sections`,
    from the manifest on disk. So the caller saves the manifest entry for
    *comp* FIRST: a block for a name the saved manifest does not hold yet is
    one the order cannot place, and it stays directly under the sentinel,
    which is exactly the history-ordered write this fixes.

    gh-2459: the line names *comp*'s source directory as *owner* (the
    manifest in hand; *root* when omitted) places it -- under a replay the
    root's manifest is the replay's, which holds no composer module -- and
    a *c_dep* by its fixed place (`_incpath.c_dep_line`).
    """
    cmake_path = root / "CMakeLists.txt"
    if not LK.exists(
        cmake_path,
        LK.absent(
            "whether a path splice_cmake_component writes or reads is there"
        ),
    ):
        return
    text = cmake_path.read_text(encoding="utf-8")
    original = text
    sub = (
        INC.c_dep_line(comp)
        if c_dep
        else INC.subdir_line(comp, root if owner is None else owner)
    )
    if sub not in text:
        if sentinel in text:
            idx = text.index("\n", text.index(sentinel)) + 1
            text = text[:idx] + sub + text[idx:]
        else:
            text += sub
    # gh-1600: a core an additional library claims is never folded into
    # lib<pkg> too. Asked of the REAL project: under `apply` this runs in a
    # temp replay whose manifest carries no `[project.libraries]` (the
    # replay's `_object._DOC_ROOT_OVERRIDE`, as gh-1046's check reads it).
    from . import _object

    cfg = C.load(root)
    if cores:
        real = _object._DOC_ROOT_OVERRIDE or root
        skip = externally_wired(root) | library_cores(
            cfg if real == root else C.load(real)
        )
        wiring = cmake_core_wiring(text, pkg, cores, skip)
        if wiring:
            idx = text.index("\n", text.index(sub)) + 1
            text = text[:idx] + wiring + text[idx:]
    if text != original:
        _textio.write_text(cmake_path, order_sections(text, cfg))
        print(f"  update  {cmake_path}")


# ── Detecting it (gh-984) ────────────────────────────────────────────────────


class Unwired(NamedTuple):
    """A component whose core reaches at least one combined library short.

    *targets* names the libraries it is missing from, so a project caught
    mid-way — gh-981's shape, where the shared library had it and the static
    archive did not — reads as the partial state it is rather than as an
    all-or-nothing failure.
    """

    core: str
    component: str
    targets: tuple[str, ...]


class Dangling(NamedTuple):
    """A wiring line naming a ``_core`` no component on disk declares."""

    core: str
    targets: tuple[str, ...]


def unwired(root: Path, cfg: dict) -> list[Unwired]:
    """Components whose OBJECT library is folded into no combined library.

    The gh-981 finding, asked of a real tree. Unlike everything else in
    ``status``, this needs no replay: it compares the project against
    *itself*, so it holds on a tree jm could not re-render. A component that
    declares a core and is named in no ``target_sources`` line is shipping a
    public header whose symbols are in no library — the exact state doppler
    was in for nine functions.

    gh-988: "named in no ``target_sources`` line" means **anywhere in the
    project**, not only in the root. jm writes its own wiring into the root,
    but a project may wire a core from the component's own CMakeLists — and
    doppler deliberately does, for a POSIX-only core, precisely to keep a
    conditional out of the jm-managed block. Reading only the root called five
    correctly-shipped cores unwired, which would gate a green project's CI.

    The scan is the same "read generously" rule as :func:`declared_cores`: the
    question is whether the symbol reaches the library, and cmake does not
    care which file said so.
    """
    cmake_path = root / "CMakeLists.txt"
    if not LK.exists(
        cmake_path, LK.check("whether a path unwired asks about is there")
    ):
        return []
    text = cmake_path.read_text(encoding="utf-8")
    targets = lib_targets(text, C.project_name(cfg))
    if not targets:
        return []
    wired = wired_pairs(root)
    shipped = shipped_cores(root)
    found = []
    for core, comp in sorted(declared_cores(root).items()):
        # gh-991: a core that reaches SOME shared/static library is shipped,
        # and there is nothing for a reader to do about which one. The finding
        # is "the symbols are in no library"; `<pkg>_lib` is where jm would put
        # them, not the only place they may legitimately be.
        if core in shipped:
            continue
        missing = tuple(t for t in targets if (t, core) not in wired)
        if missing:
            found.append(Unwired(core, comp, missing))
    return found


def dangling(root: Path, cfg: dict) -> list[Dangling]:
    """Wiring lines naming a ``_core`` no component declares.

    The mirror of :func:`unwired`, and a strictly worse failure: CMake
    rejects a ``$<TARGET_OBJECTS:>`` naming a target that does not exist, and
    does so at **configure** time. A project in this state does not build at
    all, so it is reported next to the unwired ones rather than left for
    cmake to phrase.
    """
    cmake_path = root / "CMakeLists.txt"
    if not LK.exists(
        cmake_path, LK.check("whether a path dangling asks about is there")
    ):
        return []
    text = cmake_path.read_text(encoding="utf-8")
    cores = declared_cores(root)
    per_core: dict[str, list[str]] = {}
    for target, core in _WIRING.findall(text):
        if core not in cores:
            per_core.setdefault(core, []).append(target)
    return [
        Dangling(core, tuple(targets))
        for core, targets in sorted(per_core.items())
    ]
