"""Where a project's headers live, and how an ``#include`` spells them.

gh-1583. The one owner of the header layout. Two different things share the
prefix ``native/inc`` today, and the distinction is the point of this module:

- :data:`INC_DIR` is the ``-I`` directory: what the build's include path and
  the install rule name. It does not move.
- The **header root** is the directory a project's own headers are written
  into, and :func:`include` is how an ``#include`` spells one of them
  relative to :data:`INC_DIR`. Today the header root IS :data:`INC_DIR` and
  the spelling is bare (``gain/gain_core.h``). gh-1583's decision is to
  prefix it all the way -- headers under ``native/inc/<pkg>/``, included as
  ``<pkg>/gain/gain_core.h`` -- so an installed project's headers cannot
  collide with another's. A project is prefixed from manifest schema
  :data:`PREFIXED_SCHEMA` on (:func:`prefixed`): every path jm writes or
  reads, and every ``#include`` it emits, comes from here.

Every function takes an *owner*: a path inside the project, or its manifest
as a dict. Not a bare package name -- the name alone does not say which
layout the project is in.

A test (``tests/test_gh1583_include_layout.py``) refuses a hand-spelled
``native/inc`` anywhere else in jm's modules, and an ``#include`` of a
jm-generated header in a template that does not go through
``<<inc_prefix>>``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Union

from ._perprocess import per_process
from . import _links as LK

#: The ``-I`` directory, relative to a project root: every generated
#: ``#include`` resolves from here, in the build tree and (as ``include/``)
#: once installed. It stays put when headers move under the package.
INC_DIR = "native/inc"

#: The same directory as CMake names it in a generated ``CMakeLists.txt``.
CMAKE_INC = "${CMAKE_SOURCE_DIR}/" + INC_DIR

#: gh-1583: the manifest schema from which a project's headers live under
#: ``INC_DIR/<pkg>/`` and every ``#include`` of one is spelled ``<pkg>/...``.
#: The layout is a fact about each PROJECT, not a switch in jm: a project
#: scaffolded at an older schema keeps its layout until `jm upgrade` moves
#: it, so `apply` never writes the new layout beside the old one.
PREFIXED_SCHEMA = 8

#: A path inside the project (its root, or any file under it: the nearest
#: directory holding a manifest names it), or the project's manifest itself
#: as a dict. Never a bare package name: a name does not say which layout.
Owner = Union[Path, dict]

#: gh-2095: per manifest path, the key it was loaded under and the merged
#: manifest `C.load` built: see :func:`manifest`. Per process (gh-2244): the
#: in-process runner empties it before each command, so a hand edit made
#: between two commands is read fresh.
_CFG_CACHE: "dict[str, tuple[tuple, dict]]" = per_process({})


def manifest(owner: Owner) -> dict:
    """The manifest *owner* stands for.

    Shared with :mod:`_csym` (gh-1591), whose functions take the same kind
    of owner: one answer to "which project is this", not two.

    A path owner is answered from a cache, because it is asked per include
    spelled and per symbol stemmed: 10,116 times in one `jm apply` of
    doppler, against ~130 ms for each `C.load` (measured 2026-10-08).

    gh-2095: it was keyed on the central manifest's mtime alone, but
    `C.load` merges `objects/*.toml` and `modules/*.toml` too (and reads
    `pyproject.toml` for an omitted version), so in one process a command
    that wrote only a fragment (`jm object`, `jm method` on a split
    layout) left every later reader -- `_csym`'s component test, a
    component's class name, the doc reader's methods -- on the manifest
    from before the write. What makes it stale is jm's OWN writes of TOML,
    so the key counts them (:func:`_textio.toml_writes`) rather than
    re-stamping every fragment per ask, which cost 5x here: a lookup stays
    one ``stat`` of the manifest and a dict hit. The manifest's own stamp
    stays in the key, so a hand edit of it is still seen. Inside
    `C.deferred_save`, where `C.load` serves the pending write rather than
    the disk, so does this.
    """
    if isinstance(owner, dict):
        return owner
    if isinstance(owner, str):
        raise TypeError(
            f"_incpath owner {owner!r} is a bare name: pass a path inside "
            "the project, or its manifest -- a name does not say which "
            "layout the project is in (gh-1583)"
        )
    if owner is None:
        raise TypeError(
            "_incpath owner is None: pass the project's root or manifest"
        )
    here = LK.lexical(Path(owner))
    for d in (here, *here.parents):
        toml = d / "just-makeit.toml"
        if LK.is_file(
            toml, LK.absent("whether a path manifest writes or reads is there")
        ):
            break
    else:
        # No manifest above: not a project that has declared a schema, which
        # `C.schema_version` reads as schema 1 -- the legacy layout, the only
        # one there was before a manifest could say otherwise.
        return {}
    from . import _config as C
    from . import _textio

    root = toml.parent
    # `C.load` answers from the pending write inside a deferral (gh-764),
    # and every save there replaces it, so a disk stamp says nothing about
    # it. Served as is, not copied: like a cached manifest, it is shared
    # with every reader, and readers only read.
    if C._DEFERRED is not None:
        pending = C._DEFERRED.get(C._deferral_key(root))
        if pending is not None:
            return pending
    # Keyed BEFORE the load, so a write racing it leaves an older key and
    # the next ask reloads rather than trusting a newer one.
    st = toml.stat()
    key = (st.st_mtime_ns, st.st_size, _textio.toml_writes())
    hit = _CFG_CACHE.get(str(toml))
    if hit is not None and hit[0] == key:
        return hit[1]
    cfg = C.load(root)
    _CFG_CACHE[str(toml)] = (key, cfg)
    return cfg


def prefixed(owner: Owner) -> bool:
    """Whether *owner*'s headers are prefixed with its package (gh-1583).

    THE one answer: every path and spelling below asks it, and
    ``tests/test_gh1583_one_layout_question.py`` refuses the question being
    asked anywhere else.

    >>> prefixed({"project": {"name": "p", "schema": "7"}})
    False
    >>> prefixed({"project": {"name": "p", "schema": "8"}})
    True
    """
    from . import _config as C

    return C.schema_version(manifest(owner)) >= PREFIXED_SCHEMA


def prefixed_owner(pkg: str) -> dict:
    """An owner for package *pkg* in the prefixed layout.

    For `jm upgrade` (gh-1583): while it moves a project, the manifest still
    says the old schema, so what the NEW spellings are is asked of this
    owner -- the layout's schema stays a fact only this module states.

    >>> prefix(prefixed_owner("p"))
    'p/'
    """
    return {"project": {"name": pkg, "schema": str(PREFIXED_SCHEMA)}}


def layouts(pkg: str) -> "tuple[dict, dict]":
    """An owner for package *pkg* in each header layout: prefixed, then not.

    For a tree no manifest describes (gh-1895): `jm bind` on a bare
    ``native/`` has no schema to read, so where a header actually IS is the
    only evidence of the layout. The caller asks each owner where the header
    would be (:func:`core_h`) and keeps the ones that hold it -- the layout
    stays a fact only this module states, as :func:`prefixed_owner` keeps it
    for `jm upgrade`.

    >>> [core_rel("g", o) for o in layouts("p")]
    ['native/inc/p/g/g_core.h', 'native/inc/g/g_core.h']
    """
    return (
        prefixed_owner(pkg),
        {"project": {"name": pkg, "schema": str(PREFIXED_SCHEMA - 1)}},
    )


def _pkg(owner: Owner) -> str:
    from . import _config as C

    return C.project_name(manifest(owner))


def prefix(owner: Owner) -> str:
    """What every ``#include`` of *owner*'s own headers starts with.

    >>> prefix({"project": {"name": "my_proj", "schema": "7"}})
    ''
    >>> prefix({"project": {"name": "my_proj", "schema": "8"}})
    'my_proj/'
    """
    # One manifest for both questions: a path owner is a cache lookup that
    # stamps every fragment (gh-2095), and this is jm's most-asked one.
    cfg = manifest(owner)
    return f"{_pkg(cfg)}/" if prefixed(cfg) else ""


def include(name: str, owner: Owner) -> str:
    """How an ``#include`` spells *name*, one of *owner*'s own headers.

    *name* is relative to the header root: ``gain/gain_core.h``,
    ``clib_common.h``, ``my_proj.h``.

    >>> include("clib_common.h", {"project": {"name": "my_proj", "schema": "7"}})
    'clib_common.h'
    >>> include("clib_common.h", {"project": {"name": "my_proj", "schema": "8"}})
    'my_proj/clib_common.h'
    """
    return prefix(owner) + name


#: gh-2427: every header jm names after a component or a module's cname, by
#: kind, ``{}`` being the name. Each sits in the name's :func:`core_dir`, and
#: :func:`named_header` is the one spelling of where.
NAMED_HEADERS: "dict[str, str]" = {
    "core": "{}_core.h",
    "bridge": "{}_bridge.h",
    "procglobal": "{}_procglobal.h",
}


def named_header(kind: str, name: str, owner: Owner) -> str:
    """*name*'s header of *kind* (a :data:`NAMED_HEADERS` key), relative to
    the header root.

    >>> named_header("bridge", "dsp_mix", {"project": {"name": "p"}})
    'dsp_mix/dsp_mix_bridge.h'
    """
    return f"{core_dir(name, owner)}/{NAMED_HEADERS[kind].format(name)}"


def core_include(comp: str, owner: Owner) -> str:
    """How an ``#include`` spells *comp*'s ``_core.h``.

    >>> core_include("gain", {"project": {"name": "my_proj", "schema": "8"}})
    'my_proj/gain/gain_core.h'
    """
    return include(named_header("core", comp, owner), owner)


def rel(name: str, owner: Owner) -> str:
    """*name*'s path relative to the project root, POSIX-spelled.

    >>> rel("gain/gain_core.h", {"project": {"name": "my_proj", "schema": "7"}})
    'native/inc/gain/gain_core.h'
    """
    return f"{INC_DIR}/{include(name, owner)}"


def core_rel(comp: str, owner: Owner) -> str:
    """*comp*'s ``_core.h``, relative to the project root.

    >>> core_rel("gain", {"project": {"name": "my_proj", "schema": "8"}})
    'native/inc/my_proj/gain/gain_core.h'
    """
    return rel(named_header("core", comp, owner), owner)


def layout_free(rel_posix: str, owner: Owner) -> str:
    """*rel_posix* (project-relative) with the header layout taken out: a
    header's path below the ``-I`` root with any leading ``<pkg>/`` dropped,
    anything else unchanged. It names one file the same way in both
    layouts, so a replay rendered at one schema can be compared with a tree
    already moved to the other -- a tree whose headers sit under
    ``<pkg>/`` while its manifest still says an older schema (gh-1657).

    >>> o = {"project": {"name": "p"}}
    >>> layout_free("native/inc/p/fir/fir_core.h", o)
    'inc:fir/fir_core.h'
    >>> layout_free("native/inc/fir/fir_core.h", o)
    'inc:fir/fir_core.h'
    >>> layout_free("native/src/fir/fir_core.c", o)
    'native/src/fir/fir_core.c'

    An INSTALLED copy is the same header too: the ``-I`` root installs as
    ``<prefix>/include/<pkg>/``, and a prefix inside the project (``cmake
    --install build --prefix install``) holds jm's own headers again.

    >>> layout_free("install/include/p/fir/fir_core.h", o)
    'inc:fir/fir_core.h'
    """
    head = INC_DIR + "/"
    pkg = _pkg(owner) + "/"
    if rel_posix.startswith(head):
        rest = rel_posix[len(head) :]
        return "inc:" + (rest[len(pkg) :] if rest.startswith(pkg) else rest)
    installed = "include/" + pkg
    at = rel_posix.find("/" + installed)
    if rel_posix.startswith(installed) or at >= 0:
        cut = len(installed) if at < 0 else at + 1 + len(installed)
        return "inc:" + rel_posix[cut:]
    return rel_posix


def inc_dir(root: Path) -> Path:
    """The ``-I`` directory of the project at *root*."""
    return Path(root) / INC_DIR


def resolve(root: Path, spelling: str) -> Path:
    """The file ``#include "<spelling>"`` finds through the ``-I`` directory
    of the project at *root* -- *spelling* as written, by jm or the author.

    The one join onto the ``-I`` root outside this module (gh-2427): a
    component's own header is placed by :func:`core_h`, never by joining a
    name here, and ``tests/test_gh2427_nested_layout.py`` refuses that.

    >>> resolve(Path("p"), "p/fir/fir_core.h").as_posix()
    'p/native/inc/p/fir/fir_core.h'
    """
    return inc_dir(root) / spelling


def header_root(root: Path, owner: "Owner | None" = None) -> Path:
    """The directory the project at *root* writes its own headers into.

    *owner* defaults to *root* itself; pass the package name when *root* is
    a tree whose manifest is not written yet.
    """
    return inc_dir(root) / prefix(root if owner is None else owner)


def path(root: Path, name: str, owner: "Owner | None" = None) -> Path:
    """*name*, one of the project's own headers, as a path under *root*."""
    return header_root(root, owner) / name


def core_h(root: Path, comp: str, owner: "Owner | None" = None) -> Path:
    """*comp*'s ``_core.h`` under the project at *root*."""
    return path(
        root,
        named_header("core", comp, root if owner is None else owner),
        owner,
    )


def core_dir(comp: str, owner: Owner) -> str:
    """*comp*'s directory below the header root, POSIX-spelled.

    gh-2423. THE answer to "where does this component live in the C tree":
    its ``_core.h`` is :func:`core_rel`'s ``<header root>/<core_dir>/``,
    and in the mirrored and nested layouts its generated test and benchmark
    sit at the same ``<core_dir>`` below their own trees (:func:`native_rel`).

    gh-2427: in the ``nested`` layout it follows the component's module --
    ``<module package>/<comp>``, the package being
    :func:`_config.module_package_resolved`, the one answer to where the
    module's Python lives -- so the C header tree and the Python package
    read as one path. *comp* may be a module's cname as well as an object:
    a function-bearing module's own core, a composer's bridge, and the
    collocated object (which IS the module's core) all land in the module's
    directory by the same rule. Everywhere else, and for a standalone
    component, it is the component's own name.

    >>> core_dir("fir", {"project": {"name": "p"}})
    'fir'
    >>> o = {"project": {"name": "p", "layout": "nested"},
    ...      "module": {"rx.ss.burst": {"objects": ["fir"]}}, "fir": {}}
    >>> core_dir("fir", o)
    'rx/ss/burst/fir'
    >>> core_dir("rx_ss_burst", o)
    'rx/ss/burst/rx_ss_burst'
    """
    cfg = manifest(owner)
    if layout(cfg) != "nested":
        return comp
    package = _module_package_of(cfg, comp)
    return f"{package}/{comp}" if package else comp


def _module_package_of(cfg: dict, name: str) -> str:
    """The resolved package of the module *name* belongs to: the module
    listing it as an object, else the module whose cname it is; ``""`` for
    a standalone component (gh-2427)."""
    from . import _config as C

    module = C.module_of(cfg, name)
    if not module:
        module = next(
            (m for m in C.modules(cfg) if C.module_paths(m).cname == name),
            "",
        )
    return C.module_package_resolved(cfg, module) if module else ""


#: gh-2459: the tree a project's C sources sit in, project-relative. Each
#: component (or a module's cname) has its directory below it --
#: :func:`src_dir` is the one spelling of where -- and jm's own files that
#: are no component's (the ``<pkg>_lib.c`` stub, apps, a ``c_dep``) sit at
#: fixed places below it (:func:`lib_c_rel`, :data:`APP_DIR`,
#: :func:`c_dep_path`).
SRC_DIR = "native/src"

#: The directory ``jm app`` writes a C executable's ``main()`` into.
APP_DIR = f"{SRC_DIR}/app"


def src_dir(name: str, owner: Owner) -> str:
    """*name*'s C source directory, project-relative and POSIX-spelled.

    gh-2459. THE answer to "where is this component's C": its
    ``_core.c``, ``_ext.c``, CMakeLists and every file beside them sit
    here, and the root ``CMakeLists.txt`` wires it by this path
    (:func:`subdir_line`). *name* is a component or a module's cname.

    It is :data:`SRC_DIR` / :func:`core_dir`, the directory the
    component's header has below the header root: ``<name>`` in the flat
    and mirrored layouts, ``<module package>/<name>`` in the nested one,
    so the C, the header and the Python package read as one path. A
    ``no_generate`` module's directory is the author's, written by hand
    and wired as written, so it stays ``<name>`` in every layout; a
    ``c_dep`` is not a component at all (:func:`c_dep_line`).

    >>> src_dir("fir", {"project": {"name": "p"}})
    'native/src/fir'
    >>> o = {"project": {"name": "p", "layout": "nested"},
    ...      "module": {"rx.ss": {"objects": ["fir"]}}, "fir": {}}
    >>> src_dir("fir", o), src_dir("rx_ss", o)
    ('native/src/rx/ss/fir', 'native/src/rx/ss/rx_ss')
    """
    cfg = manifest(owner)
    if _hand_written_module(cfg, name):
        return f"{SRC_DIR}/{name}"
    return f"{SRC_DIR}/{core_dir(name, cfg)}"


def _hand_written_module(cfg: dict, name: str) -> bool:
    """Whether *name* is the cname of a ``no_generate`` module."""
    from . import _config as C

    return any(
        C.module_paths(m).cname == name and C.is_no_generate_module(cfg, m)
        for m in C.modules(cfg)
    )


def at_flat_place(name: str, owner: Owner) -> bool:
    """Whether *owner*'s manifest puts *name*'s C where the flat layout
    does, ``native/src/<name>`` -- everything but a module's members and
    core under ``nested`` (gh-2459).

    >>> at_flat_place("fir", {"project": {"name": "p"}})
    True
    """
    return src_dir(name, owner) == f"{SRC_DIR}/{name}"


def src_path(root: Path, name: str, owner: "Owner | None" = None) -> Path:
    """:func:`src_dir` under *root*; *owner* defaults to *root*.

    ``None`` here is not a missing owner but "the project at *root*": a
    path inside the project names it, so *root* is always an owner to fall
    back on. :func:`src_dir` has no *root* to fall back on, so it refuses
    ``None`` rather than guess which project is meant.

    >>> src_path(Path("p"), "fir", {"project": {"name": "p"}}).as_posix()
    'p/native/src/fir'
    """
    return Path(root) / src_dir(name, root if owner is None else owner)


def fragment_name(cname: str, frag_id: str) -> str:
    """The file name of a module member's binding fragment.

    A module's ``<cname>_ext.c`` aggregates one ``<cname>_ext_<id>.c`` per
    member: an object's id is its name, a view's its lowercased class name.
    The one place that spells it; every writer, reader, ownership check and
    ``#include`` asks here. A hand-written ``*_extra.c`` hook is a different
    file, spelled by its own writers.

    >>> fragment_name("filters", "fir")
    'filters_ext_fir.c'
    """
    return f"{cname}_ext_{frag_id}.c"


def src_rel(name: str, file: str, owner: Owner) -> str:
    """*file* in *name*'s source directory, project-relative.

    >>> src_rel("fir", "fir_core.c", {"project": {"name": "p"}})
    'native/src/fir/fir_core.c'
    """
    return f"{src_dir(name, owner)}/{file}"


def src_root(root: Path) -> Path:
    """The source tree of the project at *root*: what a scan over every
    source directory starts from. A component's own directory is
    :func:`src_path`, never a name joined onto this."""
    return Path(root) / SRC_DIR


def src_dirs(root: Path, cfg: dict) -> "list[Path]":
    """Every source directory under *root*: each one directly below the
    source tree, and each component's or module's (:func:`src_dir`, which
    under ``nested`` sits deeper), sorted and once each (gh-2459).

    What a scan over "every ``native/src/<d>/``" walks. The directories
    directly below keep every reader seeing what it always saw -- a
    ``c_dep``, a hand-made directory -- and the components' add where the
    nested layout puts them, read from the manifest in hand rather than
    matched in the tree.
    """
    base = src_root(root)
    found = (
        {
            p
            for p in base.iterdir()
            if LK.is_dir(
                p, LK.check("whether a path src_dirs asks about is there")
            )
        }
        if LK.is_dir(
            base, LK.check("whether a path src_dirs asks about is there")
        )
        else set()
    )
    for name in native_names(cfg):
        d = src_path(root, name, cfg)
        if LK.is_dir(
            d, LK.check("whether a path src_dirs asks about is there")
        ):
            found.add(d)
    return sorted(found)


def src_cmakelists(root: Path, cfg: dict) -> "list[Path]":
    """The ``CMakeLists.txt`` of each of :func:`src_dirs` that has one."""
    return [
        d / "CMakeLists.txt"
        for d in src_dirs(root, cfg)
        if LK.is_file(
            d / "CMakeLists.txt",
            LK.check("whether a path src_cmakelists asks about is there"),
        )
    ]


def lib_c_rel(pkg: str) -> str:
    """The ``<pkg>_lib.c`` stub `jm new` writes, project-relative.

    >>> lib_c_rel("p")
    'native/src/p_lib.c'
    """
    return f"{SRC_DIR}/{pkg}_lib.c"


def app_path(root: Path) -> Path:
    """The directory ``jm app`` writes C executables into, under *root*."""
    return Path(root) / APP_DIR


def c_dep_path(root: Path, dep: str) -> Path:
    """A vendored ``c_dep`` directory *dep*, under *root*'s source tree.

    A ``c_dep`` is the author's C, not a component, so it never moves with
    a layout.
    """
    return src_root(root) / dep


def c_dep_line(dep: str) -> str:
    """The root ``CMakeLists.txt`` line wiring the ``c_dep`` *dep*: always
    ``native/src/<dep>``, in every layout (it is never a component's).

    >>> c_dep_line("vendor")
    'add_subdirectory(native/src/vendor)\\n'
    """
    return f"add_subdirectory({SRC_DIR}/{dep})\n"


def subdir_line(name: str, owner: Owner) -> str:
    """The root ``CMakeLists.txt`` line wiring *name*'s source directory.

    >>> subdir_line("fir", {"project": {"name": "p"}})
    'add_subdirectory(native/src/fir)\\n'
    """
    return f"add_subdirectory({src_dir(name, owner)})\n"


#: The regex for one :func:`subdir_line` (without its newline), its group
#: the directory below :data:`SRC_DIR`: one name in the flat and mirrored
#: layouts, a path in the nested one, whose last part is always the name
#: (:func:`subdir_name`).
SUBDIR_RE = rf"add_subdirectory\({re.escape(SRC_DIR)}/(\w+(?:/\w+)*)\)"


def subdir_name(path: str) -> str:
    """The component a :data:`SUBDIR_RE` group names: its last part.

    >>> subdir_name("rx/ss/fir"), subdir_name("fir")
    ('fir', 'fir')
    """
    return path.rsplit("/", 1)[-1]


def jm_subdir(path: str, cfg: dict) -> bool:
    """Whether the root wiring line for *path* (a :data:`SUBDIR_RE` group)
    is jm's to rewrite, under the manifest *cfg* (gh-2459).

    A one-part path is, as it has always been. A deeper one is jm's only
    when it is exactly where :func:`src_dir` puts one of *cfg*'s components
    (or module cnames) now, or where it put it at the last `apply`
    (:func:`applied`) -- the line a layout switch or a ``package`` change
    leaves behind until the run that moves the component rewires it. Never
    a ``c_dep``, and never read off the tree: a vendored
    ``native/src/third_party/fir`` or an empty submodule directory the
    author wires is theirs, whatever its last part is named.

    >>> o = {"project": {"name": "p", "layout": "nested"},
    ...      "module": {"rx": {"objects": ["fir"]}}, "fir": {}}
    >>> jm_subdir("rx/fir", o), jm_subdir("third_party/fir", o)
    (True, False)
    """
    from . import _config as C

    if "/" not in path:
        return True
    name = subdir_name(path)
    if name not in native_names(cfg) or path in C.c_deps(cfg):
        return False
    if path == src_below(name, cfg):
        return True
    return name not in unplaced(cfg) and path == src_below(name, applied(cfg))


#: gh-2459: the manifest keys jm itself maintains, recording what the last
#: successful `apply` placed: ``[project] applied_layout`` and, under an
#: applied ``nested`` layout, each placed module's ``applied_package``. A
#: former place is computed from them (:func:`applied`), never inferred from
#: a file in the tree. `_config.record_applied` is their one writer.
APPLIED_LAYOUT = "applied_layout"
APPLIED_PACKAGE = "applied_package"
#: gh-2459: and, beside it, the members jm has placed in that module's
#: package -- recorded by `apply` and by the command that creates one there.
APPLIED_OBJECTS = "applied_objects"


def applied(owner: Owner) -> dict:
    """*owner*'s manifest as jm last applied it (gh-2459).

    The same manifest with ``[project] layout`` replaced by the recorded
    ``applied_layout`` (``flat`` when there is none: a flat project carries
    no record, and a project last applied before the record existed reads
    as flat), and each module's ``package`` by its recorded
    ``applied_package`` where there is one. Every place function evaluated
    under it -- :func:`core_dir`, :func:`native_rel`, :func:`src_dir` --
    answers where that `apply` put the file; where the answer equals the
    current one, nothing moves.

    >>> o = {"project": {"name": "p", "layout": "nested",
    ...                  "applied_layout": "nested"},
    ...      "module": {"radio": {"objects": ["fir"], "package": "front",
    ...                           "applied_package": "radio"}}, "fir": {}}
    >>> src_dir("fir", applied(o)), src_dir("fir", o)
    ('native/src/radio/fir', 'native/src/front/fir')
    """
    cfg = manifest(owner)
    project = dict(cfg.get("project") or {})
    project["layout"] = project.get(APPLIED_LAYOUT, LAYOUTS[0])
    out = {**cfg, "project": project}
    if cfg.get("module"):
        out["module"] = {
            mod: (
                {**table, "package": table[APPLIED_PACKAGE]}
                if APPLIED_PACKAGE in (table or {})
                else table
            )
            for mod, table in cfg["module"].items()
        }
    return out


def unrecorded(owner: Owner) -> bool:
    """Whether the next full `apply` would add to jm's record: a layout it
    has not recorded placing, or under ``nested`` a module with no
    ``applied_package`` -- a project last applied by a jm before the
    record, or never (gh-2459)."""
    from . import _config as C

    cfg = manifest(owner)
    now = layout(cfg)
    was = (cfg.get("project") or {}).get(APPLIED_LAYOUT, LAYOUTS[0])
    if now != was:
        return True
    return now == "nested" and any(
        APPLIED_PACKAGE not in (cfg["module"].get(m) or {})
        for m in C.modules(cfg)
    )


def unplaced(owner: Owner) -> "set[str]":
    """The names jm has no record of placing: under an applied ``nested``
    layout, each object and the cname of every module carrying no
    ``applied_package`` -- declared since the last `apply` (gh-2459).

    A name with no record has no former place: nothing of it moves, so a
    module declared over a vendored tree never takes the tree for its old
    directory. Empty when the applied layout is not ``nested``, where a
    module's directory does not depend on its package.

    >>> o = {"project": {"name": "p", "applied_layout": "nested"},
    ...      "module": {"radio": {"objects": ["fir"]}}, "fir": {}}
    >>> sorted(unplaced(o))
    ['fir', 'radio']
    """
    from . import _config as C

    cfg = manifest(owner)
    if (cfg.get("project") or {}).get(APPLIED_LAYOUT) != "nested":
        return set()
    out: "set[str]" = set()
    for mod in C.modules(cfg):
        table = cfg["module"].get(mod) or {}
        if APPLIED_PACKAGE not in table:
            out |= set(C.module_objects(cfg, mod))
            out.add(C.module_paths(mod).cname)
        elif APPLIED_OBJECTS in table:
            cname = C.module_paths(mod).cname
            out |= {
                o
                for o in C.module_objects(cfg, mod)
                if o != cname and o not in table[APPLIED_OBJECTS]
            }
    return out


def placed(owner: Owner, name: str) -> "bool | None":
    """Whether jm's record says it placed *name* where *owner*'s manifest
    puts its source now -- for a name whose place depends on its module's
    package (gh-2459).

    A module's own directory (its cname, and the object collocated there)
    is placed when the module carries an ``applied_package`` that puts it
    here; a member, when it is also in the module's ``applied_objects``.
    ``None`` when the record cannot say: the module's record predates
    ``applied_objects``, or the project carries no record at all (last
    applied before it). Unknown, to be shown from the tree.

    >>> o = {"project": {"name": "p", "layout": "nested"},
    ...      "module": {"m": {"objects": ["a", "b"], "applied_package": "m",
    ...                       "applied_objects": ["a"]}}, "a": {}, "b": {}}
    >>> placed(o, "a"), placed(o, "b"), placed(o, "m")
    (True, False, True)
    """
    from . import _config as C

    cfg = manifest(owner)
    for mod in C.modules(cfg):
        table = cfg["module"].get(mod) or {}
        cname = C.module_paths(mod).cname
        members = C.module_objects(cfg, mod)
        if name != cname and name not in members:
            continue
        if APPLIED_PACKAGE not in table:
            # A project with no record at all (last applied before it, or
            # never): unknown. One jm has recorded: a module it never
            # placed, declared since.
            if APPLIED_LAYOUT not in (cfg.get("project") or {}):
                return None
            return False
        recorded = {
            **cfg,
            "module": {
                **cfg["module"],
                mod: {**table, "package": table[APPLIED_PACKAGE]},
            },
        }
        if src_dir(name, recorded) != src_dir(name, cfg):
            return False
        if name == cname:
            return True
        if APPLIED_OBJECTS not in table:
            return None
        return name in table[APPLIED_OBJECTS]
    return True


def src_layout_free(rel_posix: str, owner: Owner) -> str:
    """*rel_posix* (project-relative, below :data:`SRC_DIR`) as the flat
    layout names it: a file directly in a component's source directory is
    ``native/src/<name>/<file>`` wherever the layout puts that directory;
    anything else -- a ``c_dep``, a vendored tree -- is unchanged (gh-2459).

    >>> o = {"project": {"name": "p", "layout": "nested"},
    ...      "module": {"rx": {"objects": ["fir"]}}, "fir": {}}
    >>> src_layout_free("native/src/rx/fir/fir_core.c", o)
    'native/src/fir/fir_core.c'
    >>> src_layout_free("native/src/third_party/fir/fir_core.c", o)
    'native/src/third_party/fir/fir_core.c'
    """
    d, _, f = rel_posix.rpartition("/")
    below = d[len(SRC_DIR) + 1 :]
    if "/" not in below:
        return rel_posix
    name = subdir_name(below)
    cfg = manifest(owner)
    if name in native_names(cfg) and below == src_below(name, cfg):
        return f"{SRC_DIR}/{name}/{f}"
    return rel_posix


def src_below(name: str, owner: Owner) -> str:
    """*name*'s source directory below :data:`SRC_DIR`: what the root
    wiring's :data:`SUBDIR_RE` group holds for it.

    >>> src_below("fir", {"project": {"name": "p"}})
    'fir'
    """
    return src_dir(name, owner)[len(SRC_DIR) + 1 :]


#: gh-2423: ``[project] layout``. ``flat`` (the default) writes every
#: generated native test and benchmark directly in its tree; ``mirrored``
#: writes each one under the tree at its component's :func:`core_dir`, the
#: directory its header has below ``native/inc/<pkg>/``. gh-2427: ``nested``
#: mirrors the same way, and moves that directory itself under the
#: component's module path (:func:`core_dir`).
LAYOUTS = ("flat", "mirrored", "nested")

#: The trees jm writes a component's C test and C benchmark into. Each holds
#: its harness header at its root, in every layout: a nested file finds it
#: through the include directory the build adds (:func:`native_slots`).
TESTS_DIR = "native/tests"
BENCH_DIR = "native/benchmarks"

#: Each tree's shared harness, written once per project at the tree's root.
HARNESS = {TESTS_DIR: "jm_test.h", BENCH_DIR: "jm_bench.h"}

#: Every native file jm generates per component, by kind: its tree and its
#: file name, ``{}`` being the component (or a module's cname). The ONE
#: table every writer, reader, remover and build rule asks, through
#: :func:`native_rel`; ``tests/test_gh2423_mirrored_layout.py`` refuses a
#: spelling of one anywhere else in jm.
NATIVE_FILES: "dict[str, tuple[str, str]]" = {
    "test": (TESTS_DIR, "test_{}_core.c"),
    "symbols": (TESTS_DIR, "test_{}_symbols.c"),
    "bench": (BENCH_DIR, "bench_{}_core.c"),
}


def layout(owner: Owner) -> str:
    """*owner*'s ``[project] layout`` (gh-2423): ``flat`` unless declared.

    An unknown value is refused rather than read as the default: a typo
    would otherwise write the flat tree the author declared away.

    >>> layout({"project": {"name": "p"}})
    'flat'
    >>> layout({"project": {"name": "p", "layout": "mirrored"}})
    'mirrored'
    """
    raw = (manifest(owner).get("project") or {}).get("layout", LAYOUTS[0])
    if raw not in LAYOUTS:
        from . import _config as C

        C._refuse(
            [
                f"[project] layout {raw!r} is not one jm writes -- it is"
                f" one of {', '.join(repr(v) for v in LAYOUTS)} (gh-2423)"
            ]
        )
    return raw


def mirrors(owner: Owner) -> bool:
    """Whether *owner*'s generated native tests and benchmarks sit under
    their component's :func:`core_dir` -- every layout but ``flat``.

    >>> mirrors({"project": {"name": "p", "layout": "nested"}})
    True
    """
    return layout(owner) != "flat"


def native_dir(tree: str, comp: str, owner: Owner) -> str:
    """The directory *comp*'s file in *tree* sits in, project-relative.

    >>> native_dir(TESTS_DIR, "fir", {"project": {"name": "p"}})
    'native/tests'
    >>> o = {"project": {"name": "p", "layout": "mirrored"}}
    >>> native_dir(TESTS_DIR, "fir", o)
    'native/tests/fir'
    """
    if mirrors(owner):
        return f"{tree}/{core_dir(comp, owner)}"
    return tree


def native_rel(kind: str, comp: str, owner: Owner) -> str:
    """*comp*'s generated native file of *kind* (a :data:`NATIVE_FILES`
    key), project-relative and POSIX-spelled.

    >>> native_rel("bench", "fir", {"project": {"name": "p"}})
    'native/benchmarks/bench_fir_core.c'
    >>> o = {"project": {"name": "p", "layout": "mirrored"}}
    >>> native_rel("symbols", "fir", o)
    'native/tests/fir/test_fir_symbols.c'
    """
    tree, name = NATIVE_FILES[kind]
    return f"{native_dir(tree, comp, owner)}/{name.format(comp)}"


def native_path(
    root: Path, kind: str, comp: str, owner: "Owner | None" = None
) -> Path:
    """:func:`native_rel` under *root*; *owner* defaults to *root*."""
    return Path(root) / native_rel(
        kind, comp, root if owner is None else owner
    )


def harness_rel(tree: str) -> str:
    """*tree*'s shared harness header, project-relative.

    >>> harness_rel(BENCH_DIR)
    'native/benchmarks/jm_bench.h'
    """
    return f"{tree}/{HARNESS[tree]}"


def native_sources(root: Path, tree: str, owner: Owner) -> "list[Path]":
    """The ``.c`` files under *tree* where *owner*'s layout puts jm's files.

    Its root alone when flat -- a hand-made subdirectory is not where jm
    looks for its own files -- and every depth when mirrored. Sorted.
    """
    base = Path(root) / tree
    if not LK.is_dir(
        base, LK.check("whether a path native_sources asks about is there")
    ):
        return []
    found = (
        LK.rglob(base, "*.c", why=LK.check("the native sources by name"))
        if mirrors(owner)
        else LK.files(base, "*.c", why=LK.check("the native sources by name"))
    )
    return sorted(
        p
        for p in found
        if LK.is_file(
            p, LK.check("whether a path native_sources asks about is there")
        )
    )


def native_names(cfg: dict) -> "list[str]":
    """Every name jm generates native files for: each component, then each
    module's cname (a function-bearing module's own test and benchmark,
    gh-1034). A collocated object shares its module's cname; once only."""
    from . import _config as C

    names = list(C.components(cfg))
    for mod in C.modules(cfg):
        cname = C.module_paths(mod).cname
        if cname not in names:
            names.append(cname)
    return names


def _with_layout(cfg: dict, value: str) -> dict:
    """*cfg* with its ``[project] layout`` replaced by *value*."""
    return {**cfg, "project": {**(cfg.get("project") or {}), "layout": value}}


def _package_variants(cfg: dict) -> "list[dict]":
    """*cfg* as declared, with every module at its default package (its
    own path), and with every module at its recorded ``applied_package`` --
    the places a module's files may have been put by a package change jm
    did not record (gh-2459)."""
    mods = cfg.get("module") or {}
    default = {
        m: {k: v for k, v in (t or {}).items() if k != "package"}
        for m, t in mods.items()
    }
    recorded = {
        m: (
            {**t, "package": t[APPLIED_PACKAGE]}
            if APPLIED_PACKAGE in (t or {})
            else t
        )
        for m, t in mods.items()
    }
    return [cfg, {**cfg, "module": default}, {**cfg, "module": recorded}]


def misplaced(root: Path, cfg: dict) -> "list[tuple[str, str, str]]":
    """``(name, found, expected)`` for each component whose core header or
    source CMakeLists is at neither the place *cfg* puts it nor the place jm
    recorded putting it (:func:`applied`), but at another layout's place,
    or another package's -- the module's default, or its recorded one
    (gh-2459).

    Advice for `status`, never a move: a former place is only ever where
    jm's record says it put a file, so a file elsewhere -- a project
    switched by hand, or by a jm older than the record -- stays where it is
    until the author moves it. Each path project-relative.
    """
    was = applied(cfg)
    variants = [
        _with_layout(packed, v)
        for packed in _package_variants(cfg)
        for v in LAYOUTS
    ]
    out: "list[tuple[str, str, str]]" = []
    for name in native_names(cfg):
        for place, owns in (
            (
                lambda o: core_rel(name, o),
                lambda p: guarded(p, cfg, name),
            ),
            (
                lambda o: src_rel(name, "CMakeLists.txt", o),
                lambda p: (
                    LK.is_file(
                        p.parent / f"{name}_core.c",
                        LK.check(
                            "whether a path misplaced asks about is there"
                        ),
                    )
                    or LK.is_file(
                        p.parent / f"{name}_ext.c",
                        LK.check(
                            "whether a path misplaced asks about is there"
                        ),
                    )
                ),
            ),
        ):
            now, then = place(cfg), place(was)
            if LK.is_file(
                root / now,
                LK.check("whether a path misplaced asks about is there"),
            ) or LK.is_file(
                root / then,
                LK.check("whether a path misplaced asks about is there"),
            ):
                continue
            for other in variants:
                found = place(other)
                if found not in (now, then) and LK.is_file(
                    root / found,
                    LK.check("whether a path misplaced asks about is there"),
                ):
                    out.append((name, found, now))
                    break
            else:
                # Nowhere jm computes: a package the manifest no longer
                # names (a merge that kept one side's table). Looked for by
                # name, and named only when its content is the component's
                # -- advice, never a place jm moves from.
                fname = now.rsplit("/", 1)[-1]
                found = LK.rglob(
                    Path(root) / "native",
                    fname,
                    why=LK.check("where a component's header is"),
                )
                for p in sorted(p for p in found if p.parent.name == name):
                    if LK.is_file(
                        p,
                        LK.check(
                            "whether a path misplaced asks about is there"
                        ),
                    ) and owns(p):
                        out.append((name, p.relative_to(root).as_posix(), now))
                        break
    return out


def _project_root(owner: Owner) -> "Path | None":
    """The project root a path *owner* sits in; ``None`` for a manifest."""
    if isinstance(owner, dict):
        return None
    here = Path(owner).resolve()
    for d in (here, *here.parents):
        if LK.is_file(
            d / "just-makeit.toml",
            LK.check("whether a path _project_root asks about is there"),
        ):
            return d
    return None


def relocations(owner: Owner) -> "list[tuple[str, str]]":
    """``(old, new)`` for every generated native file, header and source
    file, from where jm put it at the last `apply` (:func:`applied`, the
    record in the manifest) to where *owner*'s manifest puts it now
    (gh-2423, gh-2427, gh-2459).

    Read as renames by :mod:`_createonly` (gh-1472): `apply` does not create
    a file at *new* beside one at *old*, `upgrade` and `apply` move it --
    the author's bytes come along -- and `status` names *old* until it is
    gone. Every direction from one table: switching back moves them back.

    A former place is computed, never inferred: each place function
    evaluated under the recorded layout and packages. Where it equals the
    current one nothing moves -- so a settled project, and every flat one,
    has none -- and a name with no record (:func:`unplaced`) has none.

    gh-2427: a header moves when its :func:`core_dir` does. Each header jm
    names after the component (:data:`NAMED_HEADERS`) moves, and -- when
    *owner* is a path, so the tree can be read -- every other file directly
    in the old directory too: it is the component's directory, and an
    author's header beside the core belongs with it. Files only, never a
    subdirectory, so an object of ``fir.sub`` moving ``fir/`` to
    ``fir/sub/fir/`` does not move a directory into itself; and nothing but
    the named headers is read from an old directory that is an ancestor of
    some component's new one, because what else sits there is not this
    component's. gh-2459: its C source directory moves by the same unit.

    >>> o = {"project": {"name": "p", "layout": "mirrored"}, "fir": {}}
    >>> relocations(o)[0]
    ('native/tests/test_fir_core.c', 'native/tests/fir/test_fir_core.c')
    >>> o = {"project": {"name": "p", "layout": "nested", "schema": "8"},
    ...      "module": {"dsp": {"objects": ["fir"]}}, "fir": {}}
    >>> ("native/inc/p/fir/fir_core.h", "native/inc/p/dsp/fir/fir_core.h") in (
    ...     relocations(o))
    True
    >>> o["project"]["applied_layout"] = "nested"
    >>> o["module"]["dsp"]["applied_package"] = "dsp"
    >>> relocations(o)
    []
    """
    out: "list[tuple[str, str]]" = []
    for pairs in relocations_by_name(owner).values():
        out += [p for p in pairs if p not in out]
    return out


def relocations_by_name(owner: Owner) -> "dict[str, list[tuple[str, str]]]":
    """:func:`relocations`, keyed by the component (or module cname) each
    move belongs to; a name with nothing to move is absent (gh-2459)."""
    cfg = manifest(owner)
    was = applied(cfg)
    root = _project_root(owner)
    names = [n for n in native_names(cfg) if n not in unplaced(cfg)]
    every = native_names(cfg)
    new_dirs = {core_dir(n, cfg) for n in every}
    new_src = {src_dir(n, cfg) for n in every}
    by_name: "dict[str, list[tuple[str, str]]]" = {}

    for name in names:
        out = by_name.setdefault(name, [])

        def add(pair: "tuple[str, str]", out=out) -> None:
            if pair[0] != pair[1] and pair not in out:
                out.append(pair)

        # Content is read only to REFUSE a move (gh-2459): a former place is
        # the record's, and a file there moves only when jm can show it is
        # its own -- a test or bench the component's own build names there,
        # a header directory whose core carries the component's guard, a
        # source directory whose CMakeLists builds its targets.
        builds = [] if root is None else _build_texts(root, name, (was, cfg))
        for kind in NATIVE_FILES:
            old_rel = native_rel(kind, name, was)
            if builds and not any(_names_path(t, old_rel) for t in builds):
                continue
            add((old_rel, native_rel(kind, name, cfg)))
        old_dir, new_dir = core_dir(name, was), core_dir(name, cfg)
        if old_dir != new_dir and (
            root is None or _headers_owned(root, cfg, old_dir, name)
        ):
            files = {f.format(name) for f in NAMED_HEADERS.values()}
            old_abs = None if root is None else path(root, old_dir, cfg)
            if (
                old_abs is not None
                and LK.is_dir(
                    old_abs,
                    LK.absent(
                        "whether a path relocations_by_name writes or reads is there"
                    ),
                )
                and not any(d.startswith(old_dir + "/") for d in new_dirs)
            ):
                files |= {
                    f.name
                    for f in LK.files(
                        old_abs,
                        "*",
                        why=LK.writes("the files a layout move relocates"),
                    )
                }
            for f in sorted(files):
                add((rel(f"{old_dir}/{f}", cfg), rel(f"{new_dir}/{f}", cfg)))
        old, new = src_dir(name, was), src_dir(name, cfg)
        old_abs = Path(root) / old if root is not None else None
        if (
            old != new
            and old_abs is not None
            and LK.is_dir(
                old_abs,
                LK.absent(
                    "whether a path relocations_by_name writes or reads is there"
                ),
            )
        ):
            shared = any(d.startswith(old + "/") for d in new_src)
            for f in LK.files(
                old_abs,
                "*",
                why=LK.writes("the files a layout move relocates"),
            ):
                if not shared or _named_source(f.name, name, cfg):
                    add((f"{old}/{f.name}", f"{new}/{f.name}"))
    return {n: pairs for n, pairs in by_name.items() if pairs}


def _build_texts(
    root: Path, name: str, owners: "tuple[dict, ...]"
) -> "list[str]":
    """The build files that name *name*'s test and bench sources: its
    CMakeLists at its source directory under each of *owners*, and the
    ``make`` backend's root ``Makefile``; those that exist."""
    found = [
        Path(root) / src_rel(name, "CMakeLists.txt", o) for o in owners
    ] + [Path(root) / "Makefile"]
    return [
        p.read_text(encoding="utf-8")
        for p in dict.fromkeys(found)
        if LK.is_file(
            p, LK.check("whether a path _build_texts asks about is there")
        )
    ]


def _names_path(text: str, rel_posix: str) -> bool:
    """Whether *text* names the project-relative *rel_posix* as a whole
    path token."""
    return bool(
        re.search(rf"(?<![\w.-]){re.escape(rel_posix)}(?![\w.-])", text)
    )


def _headers_owned(root: Path, cfg: dict, d: str, name: str) -> bool:
    """Whether the header directory *d* is *name*'s by its content: its
    ``<name>_core.h`` carries *name*'s own guard. A kind or hand-written
    module's core header is its author's, and is not asked; a directory
    with no core header holds nothing jm named to move."""
    from . import _config as C

    for m in C.modules(cfg):
        if C.module_paths(m).cname == name and (
            C.is_no_generate_module(cfg, m)
            or (cfg["module"].get(m) or {}).get("kind")
        ):
            return True
    core = path(root, f"{d}/{NAMED_HEADERS['core'].format(name)}", cfg)
    return not LK.exists(
        core, LK.check("whether a path _headers_owned asks about is there")
    ) or guarded(core, cfg, name)


def guarded(header: Path, cfg: dict, name: str) -> bool:
    """Whether *header* opens with *name*'s own include guard (the one jm
    renders, ``<STEM>_CORE_H``): a ``<name>_core.h`` another project wrote
    carries its own (gh-2459)."""
    from . import _csym

    if not LK.is_file(
        header, LK.check("whether a path guarded asks about is there")
    ):
        return False
    m = _csym._GUARD_LINE.search(
        header.read_text(encoding="utf-8", errors="replace")
    )
    return bool(m) and m.group(1) == _csym.upper(cfg, name)


def occupied(root: Path, cfg: dict, name: str) -> "list[str]":
    """What already occupies *name*'s place (gh-2459): every file in its
    source directory (files only: a subdirectory is another component's
    place, or nobody's), and any header jm names after it in its header
    directory. Each project-relative.

    A command creating *name* writes there only when this is empty: jm
    writes into a directory only when it can show the files there are its
    own, and before a component exists nothing there can be.
    """
    from ._extrahook import KEPT_SUFFIXES

    out: "list[str]" = []
    d = src_path(root, name, cfg)
    if LK.is_dir(d, LK.check("whether a path occupied asks about is there")):
        # The hooks jm includes by name and never writes may be staged
        # before the component exists: they are jm's contract, not files
        # it would write over.
        out += [
            f.relative_to(root).as_posix()
            for f in LK.files(
                d,
                "*",
                why=LK.absent("that a new component's directory is free"),
            )
            if not f.name.endswith(KEPT_SUFFIXES)
        ]
    # The header directory: jm writes only the headers it names there, so a
    # header of the author's beside them (a foreign type's) is left as it
    # is; one jm would write is not.
    for kind in NAMED_HEADERS:
        h = path(root, named_header(kind, name, cfg), cfg)
        if LK.is_file(
            h, LK.check("whether a path occupied asks about is there")
        ):
            out.append(h.relative_to(root).as_posix())
    return out


def refuse_occupied(root: Path, cfg: dict, name: str) -> None:
    """Refuse to create *name* where :func:`occupied` finds any file,
    naming each and what to do (gh-2459)."""
    found = occupied(root, cfg, name)
    if found:
        from . import _config as C

        C._refuse(
            [
                f"`{name}` goes in {src_dir(name, cfg)}/ and"
                f" {rel(core_dir(name, cfg), cfg)}/, which already hold"
                f" {', '.join(found)}: jm creates a component only in"
                " directories that are empty, because it cannot show files"
                " already there are its own. Move them, or choose another"
                " name or module package (gh-2459)"
            ]
        )


def _named_source(fname: str, name: str, cfg: dict) -> bool:
    """Whether *fname*, in *name*'s source directory, is a file jm names
    after *name*: its CMakeLists, a ``<name>_*`` file (core, binding,
    fragments, hooks), or one of its module's function sources."""
    from . import _config as C

    if fname == "CMakeLists.txt" or fname.startswith(f"{name}_"):
        return True
    return any(
        fname == f"{fn['name']}.c"
        for mod in C.modules(cfg)
        if C.module_paths(mod).cname == name
        for fn in C.module_functions(cfg, mod)
    )


#: gh-2423: the per-component slots :func:`native_slots` fills, which
#: `render()` refuses a template using without.
NATIVE_SLOTS = (
    "native_test_c",
    "native_symbols_c",
    "native_bench_c",
    "native_bench_inc",
    "native_test_inc",
    "native_test_inc_object",
    "native_test_inc_make",
    "core_include",
    "core_dir",
    "src_dir",
)


def _cmake_continuation(column: int) -> str:
    """The test harness's directory as one more ``PRIVATE`` include,
    aligned under the first at *column* (gh-2429)."""
    return "\n" + " " * column + f"${{CMAKE_SOURCE_DIR}}/{TESTS_DIR}"


def native_slots(owner: Owner, comp: str) -> "dict[str, str]":
    """The template slots for *comp*'s generated native test and benchmark.

    Each path is project-relative (a CMake template leads it with
    ``${CMAKE_SOURCE_DIR}/``). ``<<native_bench_inc>>`` is the benchmark
    harness's directory, always the tree's root. ``<<native_test_inc>>`` /
    ``<<native_test_inc_make>>`` add the test harness's directory to the C
    test's include path in the mirrored layout only: a flat test sits beside
    ``jm_test.h`` and a quoted include finds it there, so the flat render is
    the one jm has always written. ``<<native_test_inc_object>>`` is the
    same line for the object-core template, whose ``PRIVATE`` sits further
    right: each is aligned under the include it follows.

    >>> s = native_slots({"project": {"name": "p"}}, "fir")
    >>> s["native_test_c"], s["native_test_inc"]
    ('native/tests/test_fir_core.c', '')
    >>> s = native_slots({"project": {"name": "p", "layout": "mirrored"}},
    ...                  "fir")
    >>> s["native_bench_c"], s["native_test_inc_make"]
    ('native/benchmarks/fir/bench_fir_core.c', ' -Inative/tests')
    """
    nested = mirrors(owner)
    return {
        "native_test_c": native_rel("test", comp, owner),
        "native_symbols_c": native_rel("symbols", comp, owner),
        "native_bench_c": native_rel("bench", comp, owner),
        "native_bench_inc": BENCH_DIR,
        # Aligned under the `${CMAKE_SOURCE_DIR}` that follows `PRIVATE`.
        "native_test_inc": _cmake_continuation(12) if nested else "",
        "native_test_inc_object": _cmake_continuation(35) if nested else "",
        "native_test_inc_make": f" -I{TESTS_DIR}" if nested else "",
        # gh-2427: how an ``#include`` spells the component's ``_core.h``,
        # and its directory below the header root (a CMake template leads
        # it with ``native/inc/<<inc_prefix>>``).
        "core_include": core_include(comp, owner),
        "core_dir": core_dir(comp, owner),
        # gh-2459: the component's C source directory, project-relative.
        "src_dir": src_dir(comp, owner),
    }


#: The template slots whose value depends on which layout a project is in.
#: `render()` refuses a template that uses one when its context lacks it.
PROJECT_SLOTS = ("inc_prefix",)


def layout_slots(ctx: dict) -> "dict[str, str]":
    """The layout slot every project shares, filled under *ctx* by `render()`.

    Only ``<<inc_dir>>``: the per-project slots (:data:`PROJECT_SLOTS`) come
    from :func:`ctx_slots`, and `render()` refuses a template needing one
    that its context does not carry.
    """
    return {"inc_dir": INC_DIR}


def ctx_slots(owner: Owner) -> "dict[str, str]":
    """The layout's template slots for a render of *owner*'s files.

    ``<<inc_prefix>>`` leads every ``#include`` of a jm-generated header.

    ``jm_simd.h`` and ``jm_perf.h`` keep ONE include guard in every layout:
    they define fixed-name inline functions and macros each ``_core.h``
    calls, so a per-package guard would define them twice in a translation
    unit that includes two packages (gh-1583; version skew is gh-1606).

    >>> ctx_slots({"project": {"name": "p", "schema": "8"}})
    {'inc_dir': 'native/inc', 'inc_prefix': 'p/'}
    """
    return {"inc_dir": INC_DIR, "inc_prefix": prefix(owner)}
