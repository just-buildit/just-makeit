"""
_status.py — `just-makeit status` command.

Read-only diagnostic that shows exactly what `jm apply` would change,
before you run it. Under the v0.14 sacred/glue model that is the only
honest framing: a file is "out of sync" if and only if `apply` would
rewrite it.

Rather than byte-diffing a fresh render against disk — which over-reports
the files `apply` *merges* rather than overwrites (the package
`__init__.py`, the hybrid `_core.h`) — `status` runs `apply` on a throwaway
*copy* of the project and diffs the result against the real tree. Whatever
`apply` would do to the copy is exactly what it would do to the project:

  - MISSING — `apply` would create it (absent today).
  - STALE   — `apply` would rewrite it from the manifest: glue
              (`_ext.c`, `.pyi`, CMake) regenerated, `_core.h` declarations
              merged. Run `jm apply` to sync.
  - OK      — `apply` would leave it untouched.
  - DROPPED — (gh-426) a stale `.pyi` where a class/method/function present
              on disk has no manifest trace and vanishes in what `apply`
              would write. `.pyi` files have no sacred-fragment mechanism
              like `_core.c` does, so a hand-added stub with zero manifest
              declaration is silently deleted on regen — this is content
              loss, not routine drift, and is never suppressed by
              `status_allow`.
  - OUTDATED— (gh-949) a create-only file whose content is jm's own — the
              Makefile, `.clang-tidy`, `jm_test.h`, the common headers — and
              which differs from what this jm renders today. `apply` never
              rewrites a create-only file, so the copy/diff above is blind to
              it by construction; this is computed against the replay tree
              instead. Adopting the new render is the author's call, so it is
              reported and never counted. Files whose *starting* content jm
              renders but whose content is the author's (`_core.c`, your C
              tests, README) are excluded — they differ from their scaffold
              the moment the project is real.
  - ROOT CMAKE — (gh-1459, gh-1471) a fix the root CMakeLists.txt
              template carries outside jm's marked blocks that the
              project's file lacks. The file is the author's there, so
              `apply` never adds it; one line per fix, never counted,
              and `--diff` prints the file against today's render.
  - PACKAGING — (gh-1589) a packaging template (`cmake/<pkg>.pc.in`,
              `cmake/<pkg>-config.cmake.in`) without jm's ownership token
              that differs from today's render: `apply` never renders it,
              so no packaging fix reaches it. `jm adopt --packaging` hands
              it to jm. Advisory, never counted.
  - PKG-CONFIG — (gh-1576) a `[project] find_packages` entry with none of
              `pkg_config`, `libs_private` or `cflags` (gh-1579), which the
              installed `.pc` therefore cannot name. Advisory and never counted: the
              project works through find_package either way.
  - NOTE    — (gh-921) a method sets `pass_capacity` while its header still
              declares `max_out(state)`, so the exact allocation the opt-in
              asks for is not the one generated. Not a file `apply` would
              write and not a defect — gh-920 keeps the clamp, so the
              allocation is correct — which is why it is never counted and
              never printed under `--check`.

Your `_core.c` is yours: `apply` only ADDS a definition the manifest
declares and the file lacks (gh-1294), never rewriting what you wrote, so
hand-edited algorithm code never shows up as STALE -- a missing definition
does, under its own "STALE -- yours" heading, and only then does the summary
end with the sentence saying so (gh-1628). To rebuild a component from the
manifest (discarding its `_core.c`), use `jm regenerate <component>`.

Which headings add to the exit code, and which of those `status_allow`
can exempt, is declared once as ``_report.GATES`` (gh-1922); every verdict
the report prints is read from it.

The verb is purely read-only — it only ever writes to the throwaway copy,
never the project. Safe from CI or before a sensitive change.
"""

from __future__ import annotations

import ast
import contextlib
import difflib
import fnmatch
import functools
import io
import json
import shutil
import sys
import textwrap
from pathlib import Path

from . import _apply
from . import _cfmt
from . import _config as C
from . import _createonly
from . import _docsync
from . import _fmtprobe
from . import _pyfmt
from . import _report
from . import _scratch
from . import _stubs
from . import _csym as CSYM
from . import _textio
from . import _incpath as INC
from ._apply import _SKIP_DIRS
from ._report import Refusal
from . import _links as LK

# Directories/files never copied into the scratch tree (build artefacts,
# VCS, caches) — not manifest-owned, and copying them only slows status.
_COPY_IGNORE_NAMES = shutil.ignore_patterns(
    *_SKIP_DIRS,
    "*.so",
    "*.pyd",
    "*.pyc",
    "*.pyo",
    "compile_commands.json",
    # Not merely ignorable but pointless to copy: coverage databases can be
    # large, and the scratch tree exists only to be re-applied and diffed.
    ".coverage",
    ".coverage.*",
)


#: What `_COPY_IGNORE` asks of a name before it copies it.
_COPY_WHY = LK.compare("the project's files, copied to compare")


def _COPY_IGNORE(root: Path, directory: str, names: list) -> set:
    """`copytree` ignore: the fixed names above, any build tree, and any
    nested checkout.

    gh-1473: a build tree is recognised by `_apply.is_build_tree`, not by
    its name, so `cmake-build-debug` and `build-rel` stay out of the
    scratch -- and so out of every count `_walk_managed` makes from it.

    gh-1713: so is another checkout -- a git worktree or clone below the
    *root*, `_apply.is_other_checkout`. An agent worktree under ``.claude/``
    was copied, counted, and its own branch's edits reported as STALE here.
    """
    here = Path(directory)
    ignored = set(_COPY_IGNORE_NAMES(directory, names))
    return ignored | {
        n
        for n in names
        if _apply.is_build_tree(here / n)
        or _apply.is_other_checkout(here / n, root)
        # gh-2947: the copy reads through every link, so what holds no
        # bytes -- a link whose target is missing, a pipe or a device, one
        # behind a link or not -- is no file, and a link back to a parent
        # is not entered.
        or not (
            LK.is_file(here / n, _COPY_WHY) or LK.is_dir(here / n, _COPY_WHY)
        )
        or LK.loops(here / n)
    }


def _changed_since(live: Path, read: "bytes | None") -> bool:
    """Whether *live* no longer holds what status read from it.

    *read* is the file's bytes in status's one snapshot of the project, or
    ``None`` when the file was absent then. True when the file has been
    created, deleted or rewritten since: anything status concludes about it
    from *read* is then about a file that no longer exists (gh-2488).

    >>> import tempfile
    >>> f = Path(tempfile.mkdtemp()) / "x"
    >>> _changed_since(f, None)
    False
    >>> _ = f.write_bytes(b"a")
    >>> [_changed_since(f, r) for r in (b"a", b"b", None)]
    [False, True, True]
    """
    if not live.is_file():
        return read is not None
    return read is None or live.read_bytes() != read


def _walk_managed(base: Path) -> list[Path]:
    """Return manifest-owned files under *base*, as relative paths."""
    out: list[Path] = []
    # By the POSIX spelling, not the Path: a Windows path compares
    # case-insensitively, so `sorted(paths)` put `bootstrap.toml` before
    # `CMakePresets.json` there and after it everywhere else -- one report,
    # two orders (found by gh-1443's stale_project golden on clang-cl).
    for p in sorted(
        LK.rglob(base, "*", why=LK.check("the files status compares")),
        key=lambda q: q.as_posix(),
    ):
        if not p.is_file():
            continue
        rel = p.relative_to(base)
        if _apply.is_skipped(rel):
            continue
        out.append(rel)
    return out


def _unreconciled_buckets(
    entries: list, reasons: dict, ahead: dict, refreshable: set
) -> "dict[str, list]":
    """Split the UNRECONCILED entries by what the reader should do.

    gh-1566: the one classification both faces render. The text output
    split these inline and `--json` never saw the split at all, so a
    downstream automating on `--json` could not tell a fragment safe to
    re-render (ACTIONABLE) from one whose re-render would DELETE a working
    binding (BINDING AHEAD) -- the distinction gh-1447 ask 3 made for a human
    reader. Keys are the JSON names, in the order the text prints them.
    """
    return {
        # gh-848: the manifest moved and the file did not.
        "actionable": [
            e for e in entries if e[0] in reasons and e[0] not in ahead
        ],
        # gh-1447 ask 3: one member ahead of the manifest makes the whole
        # file's delete-and-re-render advice wrong.
        "binding_ahead": [
            e for e in entries if e[0] in reasons and e[0] in ahead
        ],
        # gh-1192: `apply` refreshes these in place.
        "apply_fixes": [
            e for e in entries if e[0] not in reasons and e[0] in refreshable
        ],
        "unexplained": [
            e
            for e in entries
            if e[0] not in reasons and e[0] not in refreshable
        ],
    }


def _unreconciled_glue(root: Path, cfg: dict) -> "set[str]":
    """Generated glue `apply` renders but never writes over an existing file.

    gh-767. `_apply._sync_missing` copies a rendered file back only when the
    real tree *lacks* it; everything else is reconciled by
    `_apply._sync_aggregates`, whose set is hand-enumerated — root CMakeLists,
    umbrella header, package ``__init__.py``, and each module's
    ``__init__.py`` / ``ext.c`` / ``CMakeLists`` / ``.pyi``. The per-object
    binding fragments were simply never added to it.

    That made them invisible twice over: `apply` leaves them frozen at
    whatever jm emitted when they were first created, and `status` cannot see
    it either — it copies the real tree into its scratch, `apply` rewrites
    neither side, and identical stale bytes compare equal. doppler carried 58
    bindings whose Python-level arity no longer matched the generator, and 45
    doctest lines divergent from the ``.pyi`` beside them, with
    ``status --check`` reporting clean throughout.

    Deleting them from the scratch is what makes them visible: `_sync_missing`
    then materializes jm's current output, and the existing comparison does
    the rest. Nothing in the real tree is touched.

    Derived from the manifest rather than globbed, so a module or object added
    later is covered without editing this. ``*_ext_*_extra.c`` is deliberately
    *not* here — that file is hand-written by contract (gh-543).

    gh-775: a **view** owns a fragment too, and enumerating only
    ``module_objects`` missed every one of them. The consequence was not that
    views went unreported — it was worse and backwards: a view fragment stayed
    in the compared set while its object siblings were excluded, so formatting
    the whole directory to the project's house style left the views, and only
    the views, failing ``--check``. doppler's gate went green -> 1 stale on
    bytes that had not changed.

    A view's fragment id is its lowercased ``class_name``, not the parent
    component it shares (gh-504). That derivation has one owner,
    ``_object._view_frag_id``, and this calls it (through
    ``_object.module_fragments``) rather than repeating
    ``.lower()`` — the two would drift, and this function existing to enumerate
    fragments while a *different* rule decided their names is how the gap
    opened.
    """
    from ._object import module_fragments

    out: set[str] = set()
    for mod in C.modules(cfg):
        cname = C.module_paths(mod).cname
        # gh-2516: the fragments this module's aggregator includes, a view
        # over another module's object among them.
        for obj, frag_id in module_fragments(cfg, mod):
            # gh-1448: `fragment = "generated"` makes this object's
            # fragments jm's content, and `_sync_missing` now renders them
            # whole. Leaving them here would say `apply` will not rewrite
            # what it just did -- and a difference in one is DRIFT, which
            # is the entire point of declaring it.
            if C.fragment_kind(cfg, obj) == C.FRAGMENT_GENERATED:
                continue
            rel = Path(
                INC.src_rel(cname, INC.fragment_name(cname, frag_id), cfg)
            )
            if (root / rel).is_file():
                out.add(rel.as_posix())
    return out


def _is_allowed(rel_posix: str, patterns: "list[str]") -> bool:
    """True if *rel_posix* matches an allow entry (exact path or fnmatch glob)."""
    return any(
        rel_posix == pat or fnmatch.fnmatch(rel_posix, pat) for pat in patterns
    )


def _pyi_symbols(text: str) -> "set[str]":
    """Return {ClassName, ClassName.method, function_name} for a .pyi source.

    Best-effort: an unparsable (e.g. mid-edit) file yields an empty set
    rather than raising, so a broken .pyi degrades to "no drop detected"
    instead of crashing status.

    gh-785: that degradation is a **fail-open** on the input where content
    loss is largest — an unparseable stub yields no symbols, so nothing is
    ever reported as dropped from it. Not fixed here (a tolerant re-parse
    would be a second, weaker member map); covered instead by the
    UNPARSEABLE section, which reports the same file from the other side.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            names.add(node.name)
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    names.add(f"{node.name}.{item.name}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
    return names


def _dropped_pyi_symbols(
    before: bytes, after: bytes, rel_posix: str
) -> "frozenset[str]":
    """Symbol names present in *before* but absent from *after* (gh-426).

    `.pyi` files are jm's alone, full-stop — unlike `_core.c`, there is no
    sacred-fragment mechanism preserving hand-added Python-visible surface
    that has no manifest declaration at all. A regen then silently drops it
    with no other signal (a normal STALE diff looks identical to routine
    reformatting). Only meaningful for `.pyi` — valid Python syntax, so
    `ast.parse` gives an exact symbol set for free.
    """
    if not rel_posix.endswith(".pyi"):
        return frozenset()
    try:
        before_syms = _pyi_symbols(before.decode("utf-8"))
        after_syms = _pyi_symbols(after.decode("utf-8"))
    except UnicodeDecodeError:
        return frozenset()
    return frozenset(before_syms - after_syms)


def _unified_diff(before: bytes, after: bytes, rel_posix: str) -> str:
    """Unified diff (disk → what apply would write) for a stale text file."""
    try:
        b = before.decode("utf-8").splitlines(keepends=True)
        a = after.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return f"    (binary file {rel_posix} differs)\n"
    return "".join(
        difflib.unified_diff(
            b, a, fromfile=f"a/{rel_posix}", tofile=f"b/{rel_posix}"
        )
    )


def _unit_line(ud) -> str:
    """One line of what jm observed about a fragment (gh-1447).

    Counts first, then the units that differ BY NAME -- which is the whole
    of the triage doppler had to write a script to do across 52 files.
    """
    if ud is None:
        return ""
    bits = [f"{len(ud.identical)} identical"]
    if ud.differing:
        bits.append(f"{len(ud.differing)} differ")
    if ud.only_here:
        bits.append(f"{len(ud.only_here)} only here")
    if ud.only_rendered:
        bits.append(f"{len(ud.only_rendered)} only in the render")
    out = f"        units: {', '.join(bits)}"
    named = list(ud.differing) + [f"{u} (only here)" for u in ud.only_here]
    if named:
        shown = ", ".join(named[:6])
        more = f", +{len(named) - 6} more" if len(named) > 6 else ""
        out += f"\n          {shown}{more}"
    return out


def run(
    root: Path,
    *,
    allow: "tuple[str, ...]" = (),
    as_json: bool = False,
    show_diff: bool = False,
    check: bool = False,
    strict_examples: bool = False,
    shared_cores: bool = False,
) -> int:
    """Print a status report; return the count of files `apply` would change.

    ``allow`` — path patterns (exact POSIX path or fnmatch glob) reported as
    ALLOWED and excluded from the returned count (combined with the
    ``[project] status_allow`` manifest list). ``as_json`` emits a structured
    report. ``show_diff`` prints a unified diff per stale file. ``check``
    collapses the advisory listings; every counted finding still prints. The
    return value is the number of counted findings (``_report.GATES``), so a
    CI gate fails exactly on real drift (gh-140).

    A stale ``.pyi`` is additionally checked for dropped symbols (gh-426): a
    class/method/function present in the on-disk file but absent from what
    `apply` would write — the signature of a hand-written stub with zero
    manifest declaration silently vanishing on regen. This is reported in a
    separate DROPPED section (printed even under ``check``) and always
    counted in the return value, ignoring ``allow``/``status_allow`` — a
    drop is real content loss, not routine drift, so it is never
    suppressible.

    ``shared_cores`` prints the gh-1117 report: component cores linked into
    more than one extension module, each of which therefore holds its own
    copy of that core's file-scope state. It is **opt-in and uncounted**, and
    both of those are measurements rather than caution. Run over doppler it
    lists 45 cores across 33 modules — the overwhelming majority correctly,
    since a pure kernel shared between modules is what the OBJECT-library
    wiring is for. Printed by default it would be permanent noise; counted, it
    would fail a green project's CI forever. The issue proposed it as a
    warning that would have "caught doppler#976 the day the second module
    appeared", and the measurement is what says otherwise: the one line that
    mattered would have been one of dozens from very early on."""
    cfg_path = root / C.FILENAME
    if not cfg_path.exists():
        print(
            f"error: no {C.FILENAME} found in {root}.\n"
            "Run 'just-makeit new' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    cfg = C.load(root)
    # gh-1906: what `apply` refuses before its first write, refused here
    # before the scratch replay, as the one `error:` line apply prints.
    _apply._refuse_impl_keys(cfg)
    # gh-183: surface jm-version skew on stderr (keeps stdout/JSON clean).
    _rec, _run = C.jm_version(cfg), C.jm_cli_version()
    if not as_json and _rec and _run != "unknown" and _rec != _run:
        print(
            f"warning: project generated with just-makeit {_rec}, running "
            f"{_run} (gh-183) — results may not reflect the pinned version.",
            file=sys.stderr,
        )
    # gh-784: names that built yesterday and do not today. `valid_identifier`
    # rejects non-ASCII since the term landed, and `apply` replays a manifest
    # through the same declaration commands — so a tree that already carries
    # one is refused by the scratch replay below, which ends the report before
    # it starts. Printed HERE, ahead of that replay, for exactly that reason:
    # the trees this section exists for are precisely the trees that no longer
    # reach the rest of the function, and one `error:` naming one name is a
    # rename-recompile-repeat loop where this names all of them at once.
    #
    # Never counted as drift — nothing here is a file apply would change — so
    # it stays out of `--check`, whose whole output is that count.
    if not as_json and not check:
        _non_ascii = C.non_ascii_names(cfg)
        if _non_ascii:
            print(
                f"NON-ASCII NAMES ({len(_non_ascii)}) — already declared, "
                "portability risk:"
            )
            for _kind, _name in _non_ascii:
                print(f"  ? {_kind} {_name!r}")
            print(
                "  GCC accepts UTF-8 identifiers as an extension and MSVC "
                "differs, so these can\n"
                "  compile on one toolchain and not another. Rename them to "
                "ASCII; jm no longer\n"
                "  accepts one, so `apply` refuses the manifest until you "
                "do."
            )
            print(f"  {_report.verdict('NON-ASCII NAMES')}")
            print()

    allow_patterns = list(allow) + C.status_allow(cfg)
    # gh-2629: a CI whose Pythons jm cannot locate (reported below as
    # CI PYTHONS, and in the JSON).
    from . import _pythons

    _ci_unlocated = [
        (p.unlocated, _is_allowed(p.rel, allow_patterns))
        for p in _pythons.ci_plan(root)
        if p.unlocated
    ]
    # gh-830: collected during the walk below.
    managed_paths: list[str] = []

    # gh-442: init-param default mismatch between the manifest and the
    # sacred header's own @param (default: X) doc — a static comparison,
    # unrelated to what `apply` would rewrite, so it's computed directly
    # against the real project rather than via the scratch-copy diff below.
    from . import _object as _obj_mod

    drift_entries: list[tuple[str, str, str, str]] = [
        (obj, name, m_dflt, h_dflt)
        for obj in C.components(cfg)
        for name, m_dflt, h_dflt in _obj_mod.init_param_drift(cfg, root, obj)
    ]

    # gh-1141: the generated copies of `[project] version` that disagree with
    # it. Same static, manifest-vs-tree shape as gh-442 above and computed the
    # same way — nothing here is a file `apply` would write, which is the
    # whole finding.
    from . import _projversion

    version_entries = [
        v
        for v in _projversion.drift(root, cfg)
        if not _is_allowed(v.rel, allow_patterns)
    ]

    # gh-1459/gh-1471: the root template's fixes outside jm's managed blocks
    # that the project's root CMakeLists.txt lacks. Static and computed from
    # the real file, like the version drift above -- `apply` never writes
    # there, which is the whole finding. Suppressed by the file or per fix
    # (`CMakeLists.txt:<key>`), on gh-984's reasoning: allowing the file
    # would silence every future fix too.
    from . import _rootcmake

    root_fixes = [
        (
            f,
            _is_allowed("CMakeLists.txt", allow_patterns)
            or _is_allowed(f"CMakeLists.txt:{f.key}", allow_patterns),
        )
        for f in _rootcmake.missing(root)
    ]
    # Today's render of that file, read inside the replay's lifetime below,
    # for `--diff`: the text to merge from.
    root_render: "bytes | None" = None

    # gh-1142: `<comp>_procglobal.h` still on disk for a component that no
    # longer declares `process_global` — the converse of gh-1140, and the same
    # static shape again. Reported, never deleted: `apply` deletes nothing
    # anywhere, and a delete path is its own decision.
    from . import _procglobal as _pg_mod

    _orphan_pg = [
        rel
        for rel in _pg_mod.orphan_headers(root, cfg)
        if not _is_allowed(rel, allow_patterns)
    ]
    # gh-2316: the same shape -- a Python benchmark on disk for an object
    # whose manifest says `no_python_bench`. The replay renders none, so no
    # diff can show it; this is the only place it is seen.
    _declined_bench = [
        rel
        for rel in C.declined_python_benches(root, cfg)
        if not _is_allowed(rel, allow_patterns)
    ]
    # gh-1983: and a binding fragment no member owns. The aggregator no
    # longer includes it, so no diff shows it -- until a member of that
    # name is added again and the add keeps it.
    from ._object import orphan_fragments

    _orphan_frag = [
        rel
        for rel in orphan_fragments(root, cfg)
        if not _is_allowed(rel, allow_patterns)
    ]

    # gh-1154: manifest `doc` values the renderer cannot carry whole. Static,
    # manifest-only, and nothing `apply` would rewrite — the same shape as
    # gh-442 and gh-1141 above.
    from . import _docstring as _doc_mod

    # gh-1703: and a composer field's `doc` that disagrees with the struct
    # member the header documents -- the header's text is what renders, so
    # the manifest's is a second copy nothing keeps equal. Static in the same
    # way, so it joins the same section rather than opening a new one.
    from . import _composer as _composer_mod

    manifest_doc_entries = [
        d
        for d in (
            _doc_mod.manifest_docs_with_sections(cfg, root)
            + _composer_mod.field_doc_drift(root, cfg)
        )
        if not _is_allowed(d.where, allow_patterns)
    ]

    # gh-921: `pass_capacity` methods whose header keeps the pre-gh-607
    # `max_out(state)`. Same static manifest-vs-header shape as gh-442 above,
    # and computed the same way — nothing here is a file `apply` would write.
    #
    # It lives in `status` rather than on the mutating commands deliberately.
    # The condition is per method, and a tree like doppler's carries dozens of
    # variable-output methods, so an `apply`-time note is a wall of lines
    # arriving at the moment the reader is watching for what changed. `status`
    # is the surface read on purpose, and this is a standing property of the
    # manifest, not an event.
    # gh-2680: a list of records naming a capacity function its header
    # does not declare -- a note, like gh-921's, for the same reason: the
    # fixed buffer it falls back to is safe, and only the opt-in is lost.
    undeclared_mo_entries: list[tuple[str, str, str]] = [
        (obj, name, mo)
        for obj in C.components(cfg)
        for name, mo in _obj_mod.undeclared_max_out_fn(cfg, root, obj)
    ]
    inert_cap_entries: list[tuple[str, str, str]] = [
        (obj, name, c_fn)
        for obj in C.components(cfg)
        for name, c_fn in _obj_mod.inert_pass_capacity(cfg, root, obj)
    ]

    # (rel_posix, state, allowed, diff_text, dropped_symbols)
    entries: list[tuple[str, str, bool, str, frozenset]] = []
    # gh-612: (path, detail) per fragment whose constructor kwlist has
    # drifted from what the manifest generates.
    # (path, detail, allowed) — gh-823. `allowed` entries are reported
    # and not counted, exactly like every other allowed deviation.
    kwargs_entries: list[tuple[str, str, bool]] = []
    # gh-1290: the same shape for a record whose `result_fields`
    # changed. Asked here for the reason gh-612 gives above for the
    # kwlist: `apply` can answer it mid-refresh, but `status`
    # redirects that stderr away, so for a fragment nobody refreshes
    # the question was never put.
    record_entries: list[tuple[str, str, bool]] = []
    # gh-2538: a property wrapper that ignores a status the manifest
    # declares (`getter_status`, a setter's `error`): the conversion
    # silently does nothing at runtime. Same shape, same allow hatch.
    property_entries: list[tuple[str, str, bool]] = []
    # gh-2555: a constructor whose create-failure block, warnings or
    # `_why` local disagree with the manifest. `apply` re-renders one that
    # is otherwise jm's; this is the one it cannot, or has not yet.
    diagnostic_entries: list[tuple[str, str, bool]] = []
    # gh-2581: (path, member, {label: why}) for a sacred fragment's member
    # lacking a SAFETY guard jm's render has (`_docsync.missing_guards`).
    # Gates, never allowed: a missing guard is not a choice an author makes.
    guard_entries: list[tuple[str, str, dict]] = []
    # gh-848: why each unreconciled fragment differs, keyed by path.
    # Kept beside `entries` rather than widened into its tuple, which
    # several call sites unpack positionally.
    unreconciled_reasons: dict[str, dict] = {}
    # gh-1447: what jm OBSERVED about each unreconciled
    # fragment, unit by unit. `before`/`after` are in hand
    # where this is filled, so it costs nothing to ask.
    unreconciled_units: dict = {}
    # gh-1447 ask 3: the members whose BINDING accepts more than the
    # manifest declares, per fragment. `signature_drift_details` reports a
    # format difference in either direction; this says which side is the
    # superset, so the advice beside it does not send the author to delete
    # a working `out=`.
    unreconciled_ahead: dict[str, tuple] = {}
    # gh-785: (path, lineno, message, [at-risk member names]) per `.pyi` on
    # disk that does not parse *and* holds hand-owned members. Only that
    # intersection: a broken stub with nothing hand-written in it is
    # repaired by the next render at no cost, and reporting it would train
    # the reader past the one that costs everything.
    unparseable_entries: list[tuple[str, int, str, list[str]]] = []
    ok_count = 0
    # gh-1641: files that differ from jm's render only in CRLF versus LF.
    eol_entries: list[str] = []
    # gh-2488: (path, allowed) for a file the replay changed whose live
    # copy was written while status ran -- not drift, not current: unknown.
    racing_entries: list[tuple[str, bool]] = []
    superseded_pairs: "list[tuple[str, str]]" = []
    relocating_pairs: "set[tuple[str, str]]" = set()
    with (
        _scratch.or_full("jm status"),
        _scratch.directory(_scratch.STATUS) as tmp,
    ):
        # gh-764: `root.name` is "" for a relative root — `jm status` run as
        # `_status.run(Path("."))` collapsed the scratch path onto the temp
        # directory itself and died in `copytree` with FileExistsError.
        # Resolve for the *name* only; `root` itself stays as the caller gave
        # it, so reported paths are unchanged.
        _name = root.resolve().name or "project"
        # Each tree under a parent of its own, so no project name can be
        # another tree's path: with `scratch` at `<tmp>/<name>`, a project
        # directory named `jm-snapshot` was the snapshot's parent and the
        # copy died with FileExistsError (gh-2488 review).
        scratch = Path(tmp) / "scratch" / _name
        # gh-2488: ONE read of the live tree, and every comparison below is
        # against it. `snap` is that read, kept untouched; `scratch` is a
        # copy of it for the replay to change. Comparing the replay with the
        # live tree re-read afterwards reported whatever was written in
        # between -- a `.pytest_cache` entry, a hand-written note -- as
        # STALE, a file `jm apply` would rewrite, although apply never
        # touches it. The second copy reads only the private temp tree, so
        # nothing can move under it, and `_COPY_IGNORE` has already kept the
        # caches and build trees out of both.
        snap = Path(tmp) / "snapshot" / _name
        # gh-3135: a large file jm never looks inside is empty in both
        # copies, so it is there to be named and equal to itself.
        _named = "\n".join(
            p.read_text(encoding="utf-8", errors="replace")
            for p in C.manifest_files(root)
        )
        LK.copytree(
            root,
            snap,
            ignore=functools.partial(_COPY_IGNORE, root),
            copy_function=functools.partial(_scratch.copy, named=_named),
            why=_COPY_WHY,
        )
        shutil.copytree(snap, scratch, symlinks=True)
        # gh-767: drop the glue `apply` renders but never writes back, so the
        # replay below materializes jm's current output for it and the
        # comparison can see it at all. Scratch only — the real tree is never
        # touched, and these are reported in their own section because
        # `jm apply` will *not* fix them.
        unreconciled = _unreconciled_glue(scratch, cfg)
        for _rel in unreconciled:
            (scratch / _rel).unlink()
        # Run apply on the copy so we observe its real reconciliation
        # (glue regenerated, _core.h merged, _core.c preserved). Suppress
        # its progress output — status prints its own report.
        # honor_status_allow=False (gh-441): apply itself now skips
        # status_allow-matched files so a real `jm apply` never clobbers
        # hand-maintained content, but this throwaway replay must still
        # regenerate them to compute the genuine before/after diff below —
        # otherwise every allowed file would look up-to-date (never
        # written) instead of classified ALLOWED, and the gh-426
        # dropped-symbol check would go blind for exactly the files it
        # exists to guard.
        # gh-609: also suppress stderr — the same replay triggers
        # `_patch_step_impls`'s impl-overwrite warning against the *scratch*
        # copy, which would otherwise leak a misleading "overwriting the
        # header" message about a throwaway temp path even though `status`
        # never touches the real project. The resulting STALE entry below
        # already reports the real divergence.
        # gh-886: the buffers are named, because a *fatal* apply is not
        # progress. When the replay refuses — an old pin, a key this jm no
        # longer accepts, a half-finished migration — its `error:` line went
        # into a StringIO that was thrown away with the frame, and its
        # `sys.exit(1)` propagated out through `status`. The user got two
        # warnings, no report, exit 1, and no reason: the diagnostic is
        # unavailable in exactly the situation it exists for, and fails in
        # the least informative way available. Suppressing progress and
        # suppressing errors were one decision sharing one redirect.
        _replay_out, _replay_err = io.StringIO(), io.StringIO()
        # gh-949: keep the replay. Everything below compares the scratch copy
        # before `apply` against the scratch copy after it, which is blind to
        # a create-only file by construction — `apply` does not rewrite one, so
        # both sides carry whatever the project already had, however many
        # versions behind that is. The replay tree is the only place jm's
        # *current* render of those files exists.
        replay_root = Path(tmp) / "replay"
        # gh-2344: the fragments deleted above are what decides what the
        # aggregator publishes, so the replay reads the user's.
        from . import _object as _obj

        _obj._FRAGMENT_ROOT_OVERRIDE = snap
        try:
            with (
                contextlib.redirect_stdout(_replay_out),
                contextlib.redirect_stderr(_replay_err),
            ):
                _apply.run(
                    scratch,
                    honor_status_allow=False,
                    replay_out=replay_root,
                    # gh-2465: reported below as ORDER, not refused.
                    refuse_order=False,
                    # gh-2941: reported below as RENUMBER, not refused.
                    refuse_renumber=False,
                )
        except (SystemExit, Refusal) as _exc:
            # stderr first: that is where apply puts `error:`. stdout is the
            # fallback for the few exits that print there, and is not shown
            # otherwise — it is the progress log this block exists to hide.
            # gh-2440: a refusal raised rather than printed carries its own
            # `error:` lines.
            _why = (
                _replay_err.getvalue().strip()
                or _replay_out.getvalue().strip()
            )
            # gh-3135: a disk that filled up is not a refused manifest.
            _scratch.room(tmp)
            if isinstance(_exc, Refusal):
                _why = "\n".join(filter(None, [_why, _exc.report()]))
            print(
                "error: the internal `apply` replay refused this manifest, "
                "so no status report can be produced.\n"
                "It ran on a scratch copy — your project was NOT modified.",
                file=sys.stderr,
            )
            for _ln in (
                _why or "(apply exited without a message)"
            ).splitlines():
                print(f"  {_ln}", file=sys.stderr)
            print(
                "\nResolve the above, then re-run `just-makeit status`. "
                "Running `just-makeit apply` directly\n"
                "shows the same failure with its full output.",
                file=sys.stderr,
            )
            _code = getattr(_exc, "code", 1)
            raise SystemExit(_code if isinstance(_code, int) else 1) from None
        finally:
            _obj._FRAGMENT_ROOT_OVERRIDE = None
        _scratch.room(tmp)

        # gh-1361: the link-check table is derived from the binding, and the
        # scratch copy above swapped every unreconciled fragment for a fresh
        # render. For a component whose fragment is one of those, derive the
        # expected table from the REAL fragment -- the one that compiles --
        # as `apply` itself does.
        from . import _linkcheck

        for _comp in C.object_order(cfg):
            _srcs = _linkcheck.binding_sources(snap, cfg, _comp)
            if any(
                s.relative_to(snap).as_posix() in unreconciled for s in _srcs
            ):
                _linkcheck.write(scratch, cfg, _comp, binding_root=snap)

        # gh-949: computed inside the temp directory's lifetime, against the
        # project as it was read rather than the scratch copy. For a
        # versioned file the two are identical (that is the whole point —
        # `apply` never touched it), so this is the same answer with the
        # honest operand. gh-2488: that read is `snap`, not the live root
        # read again now, so every finding here describes the same tree.
        # `status_allow`/`--allow` suppress it like any other deviation: a
        # project that has deliberately taken its Makefile over says so once
        # and stops hearing about it. Suppressible because adopting jm's
        # render is the author's call — unlike the gh-426 dropped symbol
        # beside it, nothing is being lost here.
        # gh-1899: a Makefile still rendered for the other backend is a
        # backend mismatch, reported as drift. Reporting it as OUTDATED sent
        # the author to "upgrade jm" for a file the manifest made wrong.
        from . import _apply as _apply_mod
        from . import _new as _new_mod

        _backend = None
        _cur_mf = replay_root / "Makefile"
        _other = _new_mod.other_backend(cfg)
        if _cur_mf.is_file() and _new_mod.is_other_backend_makefile(
            snap,
            _cur_mf.read_text(encoding="utf-8").replace("\r\n", "\n"),
            _other,
            lambda: _apply_mod._other_backend_makefile(cfg, snap),
        ):
            _backend = _other
        # gh-2465: the author's definitions against the declarations the
        # replay renders -- the same call `apply` refuses on, asked of the
        # same render, inside the temp tree's lifetime.
        from . import _ctorsig

        _order_drift = _ctorsig.order_drift(snap, replay_root, cfg)
        # gh-2941: the enums renumbered against jm's record -- the one
        # comparison `apply`'s refusal reads, asked of the manifest.
        _renumbered = C.renumbered(cfg)
        # gh-2574: a method's `why` the header lacks, against the same
        # render -- `apply` only adds declarations to a sacred header.
        _why_drift = _ctorsig.why_drift(snap, replay_root, cfg)
        outdated_entries = [
            (p, _is_allowed(p, allow_patterns))
            for p in _createonly.outdated(snap, replay_root)
            if not (_backend and p == "Makefile")
        ]
        backend_entries = (
            [("Makefile", _backend, _is_allowed("Makefile", allow_patterns))]
            if _backend
            else []
        )
        # gh-1589: a packaging template scaffolded before it was born owned
        # carries no token, so `apply` never renders it and, being
        # RECONCILED, it is never OUTDATED either. When it differs from
        # today's render it is behind on fixes nothing will deliver; name it
        # and the command that hands it to jm. Same operands as `outdated`.
        from . import _adopt

        packaging_entries = [
            (v, _is_allowed(v.path, allow_patterns))
            for v in _adopt.packaging_survey(
                snap, replay_root, C.project_name(cfg)
            )
            if v.state == "behind"
        ]
        # gh-975: the other half of what the replay knows about a create-only
        # file — not "is it behind" but "can jm still write into it". Same
        # operands as `outdated` above and for the same reason: the project
        # as read (`snap`), inside the temp tree's lifetime.
        unanchored_entries = [
            (p, a, _is_allowed(p, allow_patterns))
            for (p, a) in _createonly.missing_anchors(snap, replay_root)
        ]
        # gh-2942: two trees `apply` warns about, gating, and leaves as
        # they are -- so `status` must say so too, or `--check` passes a
        # tree that does not build. A declared function no source defines,
        # beside extra core sources jm cannot read (so it does not append
        # one); and a family header whose invocation never closes or is
        # written twice (so it does not sync it). Asked of the project as
        # read, against the replay's render, by the functions `apply` asks.
        undefined_entries = _apply.undefined_beside_extra_sources(
            snap, replay_root, cfg
        )
        family_entries = _apply.family_invocation_problems(snap, cfg)
        # gh-1626: the cores `apply` leaves unwired, asked of the scratch
        # copy it has just run on -- so the UNWIRED advice below is decided
        # by what apply DID, not by a second account of what it does. A
        # `no_generate` module or a c_dep owns its CMakeLists and gets only
        # an `add_subdirectory`, so its core is never wired; the advice
        # promised an apply that could not come. Inside the temp tree's
        # lifetime, like `outdated` above.
        #
        # And which cores jm's own render wires at all: one apply leaves
        # unwired although its render has the line could not PLACE it (a
        # missing `# ── Modules` anchor, gh-975), which is a different fix
        # from a core jm never writes a line for.
        #
        # gh-1840: "apply wires it" is a core the scratch still DECLARES
        # after the apply and no longer reports unwired. Asked only as "not
        # unwired", a core the apply had erased -- an author's OBJECT library
        # in a CMakeLists it regenerates -- read as one it had wired, and the
        # advice promised a line that never came.
        from . import _libwiring

        _apply_wires = set(_libwiring.declared_cores(scratch)) - {
            u.core for u in _libwiring.unwired(scratch, cfg)
        }
        _jm_renders_wiring = {
            c for _t, c in _libwiring.wired_pairs(replay_root)
        }
        # gh-1459: the replay's root file is jm's current render of this
        # project's, managed blocks included -- the text `--diff` offers.
        if show_diff and root_fixes:
            _rr = replay_root / "CMakeLists.txt"
            root_render = _rr.read_bytes() if _rr.is_file() else None

        # gh-2299: what jm OWNS is what its replay renders, and the manifest
        # it renders from (a fragment is read, never rendered). The scratch
        # copy also holds every file jm never writes -- a tool cache, an
        # author's notes -- which the replay leaves unchanged by definition,
        # so counting "unchanged" over the copy counted each as a match.
        _owned_paths = {p.as_posix() for p in _walk_managed(replay_root)} | {
            p.relative_to(scratch).as_posix()
            for p in C.manifest_files(scratch)
        }
        # gh-2429: a native layout move `apply` makes renders its file at
        # the new place, absent from the tree until the move. It is that
        # move, listed once under SUPERSEDED -- not also a file `apply`
        # will create. Still counted: `apply` changes the tree.
        _moving = {n for _o, n in _createonly.relocating(snap)}
        # gh-2488: and the SUPERSEDED report below asks the same snapshot,
        # so its "`jm apply` makes these moves" agrees with `moved` here.
        superseded_pairs = _createonly.superseded(snap)
        relocating_pairs = set(_createonly.relocating(snap))
        for rel in _walk_managed(scratch):
            real = snap / rel
            after = (scratch / rel).read_bytes()
            rel_posix = rel.as_posix()
            # gh-830: every managed path, so an allow entry that
            # matches none of them can be named below.
            managed_paths.append(rel_posix)
            dropped: frozenset = frozenset()
            before = real.read_bytes() if real.is_file() else None
            # gh-2488: a file the replay changed is a finding about the
            # live project only while the live file is still what was read.
            # One written since -- by the build, an editor, a test run --
            # cannot be classified from this run's read, in either
            # direction, so it is named as that and gates: `--check` must
            # not pass over an owned file it could not compare. A file the
            # replay did NOT change is never re-read at all: it matched in
            # the snapshot, whatever has been written to the tree since.
            if before != after and _changed_since(root / rel, before):
                racing_entries.append(
                    (rel_posix, _is_allowed(rel_posix, allow_patterns))
                )
                continue
            if before is None:
                state = "moved" if rel_posix in _moving else "missing"
                diff = ""
            else:
                # gh-785: asked before the equality shortcut below, and
                # before anything classifies the file. An unparseable `.pyi`
                # is the one finding here that `jm apply` does not fix but
                # *consumes* — the render it writes parses, so after the
                # apply there is nothing left to detect and nothing left to
                # recover. This is the only place it can still be said while
                # the members are still on disk.
                if rel_posix.endswith(".pyi"):
                    _lost = _stubs.hand_owned_at_risk(
                        cfg, before.decode("utf-8", "replace")
                    )
                    _exc = _stubs.parse_error(
                        before.decode("utf-8", "replace")
                    )
                    if _exc is not None and _lost:
                        unparseable_entries.append(
                            (rel_posix, _exc.lineno or 0, _exc.msg, _lost)
                        )
                if before == after:
                    ok_count += rel_posix in _owned_paths
                    continue
                # gh-1641: a CRLF checkout of a current file. Its own state,
                # never counted: no tool the build runs reads it differently,
                # and STALE sent every Windows clone's CI red over nothing.
                if _textio.eol_only(before, after):
                    eol_entries.append(rel_posix)
                    continue
                # Everything below reads the CONTENT, so it compares the two
                # with the line endings out of the way -- a CRLF file with one
                # real change otherwise diffs, and parses, as every line.
                before, after = _textio.lf(before), _textio.lf(after)
                # gh-767: "stale" means `jm apply` will rewrite this. For the
                # unreconciled glue it will not — saying so would send the
                # reader to a command that changes nothing.
                state = (
                    "unreconciled" if rel_posix in unreconciled else "stale"
                )
                # gh-777: except when the difference is a member jm generates
                # that is simply absent. `apply` *does* put that back
                # (`transplant_missing_bindings`), so it is reconcilable and
                # belongs in the drift count — the bucket is for a body that
                # differs, which is the author's. Without this split a project
                # could carry a member its `.pyi` advertises and its extension
                # does not define, indefinitely, with CI green.
                if state == "unreconciled" and _docsync.absent_members(
                    before.decode("utf-8", "replace"),
                    after.decode("utf-8", "replace"),
                ):
                    state = "stale"
                # gh-2581: a member both sides define that lacks a guard
                # jm now emits. Asked of every unreconciled fragment, STALE
                # ones included -- an absent member elsewhere in the file is
                # apply's to add and says nothing about this one's body. Only
                # here: the replay above swallowed apply's own warning, so
                # nothing else counts it.
                if rel_posix in unreconciled:
                    for _m, _g in sorted(
                        _docsync.missing_guards(
                            before.decode("utf-8", "replace"),
                            after.decode("utf-8", "replace"),
                        ).items()
                    ):
                        guard_entries.append((rel_posix, _m, _g))
                # gh-612: a fragment whose constructor kwlist no longer
                # agrees with what the manifest generates. jm has been able
                # to answer this since doppler#616, but only ever asked it
                # mid-refresh (`warn_init_kwargs_drift`), and `status`
                # redirects that stderr away — so for a fragment nobody
                # refreshes, which is exactly the hand-owned case this comes
                # from, the question was never put. Asking it here costs
                # nothing: `before` and `after` are already in hand.
                # gh-848: UNRECONCILED was a bare list of paths, and its
                # entries are two different things — a body the author wrote
                # (permanent, nothing to do) and a fragment predating a
                # codegen change (a fix sitting undelivered). doppler carried
                # 75 of these unchanged across many pins, so the two that had
                # become actionable — a feature released that day sat in
                # their delta — were indistinguishable from the 73 that never
                # will be. `before`/`after` are already in hand, and the
                # comparison is the one `warn_signature_drift` already makes.
                if state == "unreconciled":
                    _why = _docsync.signature_drift_details(
                        before.decode("utf-8", "replace"),
                        after.decode("utf-8", "replace"),
                    )
                    if _why:
                        unreconciled_reasons[rel_posix] = _why
                        # `_adopt.binding_ahead` is THE direction predicate
                        # -- `adopt --check` refuses on it. A second copy
                        # here is the peer pair that drifts.
                        from . import _adopt as _adopt_dir

                        _ahead = _adopt_dir.binding_ahead(
                            before.decode("utf-8", "replace"),
                            after.decode("utf-8", "replace"),
                        )
                        if _ahead:
                            unreconciled_ahead[rel_posix] = _ahead
                    # gh-1447: the four counts, whichever bucket it lands
                    # in. The report used to assert a CAUSE it had not
                    # established; these are what it can actually see.
                    unreconciled_units[rel_posix] = (
                        _docsync.fragment_unit_diff(
                            before.decode("utf-8", "replace"),
                            after.decode("utf-8", "replace"),
                        )
                    )
                if state in ("unreconciled", "stale"):
                    *_, _detail = _docsync.init_kwargs_drift(
                        before.decode("utf-8", "replace"),
                        after.decode("utf-8", "replace"),
                    )
                    if _detail:
                        # gh-823: `status_allow` is the escape hatch for the
                        # gate this now feeds, so it has to reach here — an
                        # allowlist a project cannot use is an opt-out that
                        # does not exist. Through `_is_allowed`, the same
                        # matcher every other allowed path goes through, so
                        # one entry means the same thing everywhere.
                        #
                        # Recorded WITH that verdict rather than dropped on
                        # it. Dropping made an exempted constructor vanish
                        # from the report entirely: nothing listed it, the
                        # summary went back to a bare "OK — up to date" over
                        # a constructor the generator disagrees with, and
                        # there was no way to audit which exemptions existed
                        # or to notice one that had stopped diverging. Every
                        # other allowed deviation stays visible and uncounted;
                        # so does this.
                        kwargs_entries.append(
                            (
                                rel_posix,
                                _detail,
                                _is_allowed(rel_posix, allow_patterns),
                            )
                        )
                    _diag, _ = _docsync.init_diagnostics_drift(
                        before.decode("utf-8", "replace"),
                        after.decode("utf-8", "replace"),
                    )
                    if _diag:
                        diagnostic_entries.append(
                            (
                                rel_posix,
                                _diag,
                                _is_allowed(rel_posix, allow_patterns),
                            )
                        )
                    _rec = _docsync.record_drift(
                        before.decode("utf-8", "replace"),
                        after.decode("utf-8", "replace"),
                    )
                    if _rec:
                        record_entries.append(
                            (
                                rel_posix,
                                _rec,
                                _is_allowed(rel_posix, allow_patterns),
                            )
                        )
                diff = (
                    _unified_diff(before, after, rel_posix)
                    if show_diff
                    else ""
                )
                # gh-426: a hand-written .pyi symbol with no manifest trace
                # at all vanishes on regen looking like routine STALE drift.
                dropped = _dropped_pyi_symbols(before, after, rel_posix)
            entries.append(
                (
                    rel_posix,
                    state,
                    _is_allowed(rel_posix, allow_patterns),
                    diff,
                    dropped,
                )
            )

    # gh-767: reported, but not part of the gate. Failing `--check` on these
    # would turn every existing project's CI red — the gh-752 precedent
    # (report the count, let a project opt into strictness separately) is the
    # project's own answer to that tension.
    #
    # gh-1192: this comment used to add "and `jm apply` will not fix them",
    # which is false for a large minority of them. Measured on doppler at
    # 0.71.1: of 87 fragments, **30** are ones `apply` rewrites in place — 24
    # doc-only and 6 structural. They were being filed under "these differ
    # because you wrote them that way. Nothing to do; they stay unreconciled
    # permanently", which is an instruction to stop looking, given about files
    # one command fixes.
    #
    # `refreshable` is the set `apply` would change, asked of the code that
    # does the changing rather than inferred — see `refresh_module_fragment_
    # docs(dry_run=True)`. `status` cannot learn it any other way: it deletes
    # these fragments from its scratch so a fresh render materializes, so the
    # in-place path is the one thing its own replay never exercises.
    #
    # The gate is deliberately NOT widened here. Making 30 files fail
    # `--check` on a downstream that has been green is a separate decision
    # with a measured cost, and this change is about the report telling the
    # truth.
    unreconciled_entries = [e for e in entries if e[1] == "unreconciled"]
    refreshable: set = set()
    if unreconciled_entries:
        # Only the modules that actually have one, and nothing at all in the
        # common case of none: the pass renders every fragment of every module
        # it is given, measured at 6.2s over doppler's 87. A report nobody is
        # reading should not cost that on every `jm status`.
        _cnames = {
            C.module_paths(m).cname: m
            for m in C.modules(cfg)
            if not C.is_no_generate_module(cfg, m)
        }
        _mods = {
            _cnames[part]
            for e in unreconciled_entries
            for part in [Path(e[0]).parent.name]
            if part in _cnames
        }
        _buf = io.StringIO()
        for _m in sorted(_mods):
            # gh-2538: the one widening of the gate here, and a narrow one.
            # A property wrapper that ignores a status its row declares is a
            # property documented to raise that never does, whoever wrote
            # it -- and `apply` refuses it, so `--check` must too.
            _props: "list[tuple[str, str]]" = []
            try:
                with (
                    contextlib.redirect_stdout(_buf),
                    contextlib.redirect_stderr(_buf),
                ):
                    refreshable |= {
                        (
                            p_.relative_to(root) if p_.is_absolute() else p_
                        ).as_posix()
                        for p_ in _docsync.refresh_module_fragment_docs(
                            root,
                            cfg,
                            only_mod=_m,
                            dry_run=True,
                            property_findings=_props,
                        )
                    }
            except Exception:
                # A report that cannot be produced must not take the whole
                # status down with it: the fragments then stay in the
                # author-owned bucket, which is where they were before.
                continue
            property_entries += [
                (_p, _d, _is_allowed(_p, allow_patterns)) for _p, _d in _props
            ]
    entries = [e for e in entries if e[1] != "unreconciled"]
    drift = [e for e in entries if not e[2]]
    allowed = [e for e in entries if e[2]]
    dropped_entries = [e for e in entries if e[4]]
    n_dropped_files = len(dropped_entries)
    # gh-426: a symbol drop is never suppressed by status_allow/--allow —
    # it must count toward the CI-gating return value even for an allowed
    # file, or a status_allow entry silently hides real content loss behind
    # "this file always drifts, that's expected."
    # gh-442: same treatment for a default-doc mismatch — not suppressible,
    # always counted, so `jm status --check` actually gates on it.
    # gh-752: a burn-down number for authored @code too wide for its stub.
    # Reported on both the clean and the drifting path, because it is not
    # drift — the project can be perfectly in sync and still carry examples
    # that no downstream 79-col gate can pass. A count only; `jm apply` prints
    # the sites.
    from . import _codecheck

    _wide = len(_codecheck.scan(root, cfg))
    # gh-760: strict mode makes that count a gate. Computed here rather than
    # beside its report, so the JSON path — which returns before the text
    # rendering — gates identically. A gate that fires for a human and not
    # for `--json` is the shape a CI consumer discovers the hard way.
    _strict = strict_examples or C.strict_examples(cfg)
    # gh-806: a `test_*_core.c` / `bench_*_core.c` that no build file compiles.
    # Computed here, above the JSON return, for the same reason `_wide` is:
    # the gate must fire identically for a human and for a CI consumer.
    from . import _hollow

    # gh-1033: `None` is "the scan stood down", which is emphatically not
    # "no orphans" — see `_hollow.orphans`. Kept as a separate flag rather
    # than folded into the empty list, because every consumer below (the
    # count, the listing, the JSON, the one-line summary) would otherwise
    # report an unread tree as a clean one, which is the whole finding.
    _orphans_raw = _hollow.orphans(root, cfg)
    _orphans_unchecked = _orphans_raw is None
    _orphans = _orphans_raw or []
    _orphan_allowed = {
        o.rel: _is_allowed(o.rel, allow_patterns) for o in _orphans
    }
    _silent = _hollow.silent_benches(root, cfg)
    # gh-2494: a bench target `jm bench` never runs. Gates like an orphan,
    # beside which it is computed for the same JSON-parity reason. Its
    # stand-down is the orphans' -- both read `_hollow._build_files` -- so
    # `_orphans_unchecked` already says when neither scan ran.
    _unrun = _hollow.unrun_benches(root, cfg) or []
    _unrun_allowed = {
        u.key: _is_allowed(u.key, allow_patterns) for u in _unrun
    }
    # gh-984: components whose OBJECT library reaches no combined C library,
    # and wiring lines naming a core that is gone. Computed here, above the
    # JSON return, for the reason `_wide` and `_orphans` are: a gate that
    # fires for a human and not for `--json` is found the hard way.
    #
    # Alone among the findings here this needs no replay — it compares the
    # project against itself — so it also answers on a tree jm could not
    # re-render, and costs two file reads.
    # gh-1076: the sacred header's `create()` against the one the manifest
    # renders. Computed here, above the JSON return, for the reason `_wide`
    # and `_orphans` are — a gate that fires for a human and not for `--json`
    # is found the hard way.
    from . import _ctorsig

    _ctor_drift = _ctorsig.drift(root, cfg)
    # gh-1502: the header's @code example against the prototype beside it.
    # Advisory -- never counted into drift_count, never in the `--check` exit
    # code: the example is author text jm does not rewrite, so a gating
    # finding would be one the author could clear only by retyping jm's.
    _example_drift = _ctorsig.example_drift(root, cfg)
    # gh-2954, gh-2962: a public header still including a dependency that
    # does not ship, or a param header nothing names, in a line jm will not
    # remove. Advisory.
    from ._init import omitted_param_headers, unlinked_includes

    _unlinked = unlinked_includes(root, cfg)
    # gh-3003: a param header jm left out because it is not there. Advisory.
    _omitted = omitted_param_headers(root, cfg)
    from . import _libwiring
    from . import _procglobal

    _unwired = _libwiring.unwired(root, cfg)
    _dangling = _libwiring.dangling(root, cfg)
    # gh-1313: an opt-out that does not say why, or a reason that outlived it.
    _opt_outs = C.no_generate_findings(cfg)
    _shared = _procglobal.shared_cores(cfg)
    # gh-1685: which reading each capsule / composer `backing` took.
    from . import _csym

    _backings = _csym.backings(cfg)
    # Suppressed by the file, like the UNANCHORED entry beside it, and ALSO
    # per component via `CMakeLists.txt:<core>`.
    #
    # Both, not one. Allowing the file is a project saying it owns this
    # wiring — gh-975 established that, and it stays true here: jm looks for
    # one exact `target_sources` spelling, so an author who links their cores
    # some other way would otherwise get a finding they cannot clear.
    #
    # The per-component key exists because that is a heavy hammer for the
    # common case. A root CMakeLists is `partial`, so it drifts as soon as the
    # author adds anything of their own, and `CMakeLists.txt` in status_allow
    # is the obvious way to quiet that — which would then silence every future
    # component too. Naming the one core kept out of the library on purpose
    # says only what is meant.
    _wiring_allowed = {
        u.core: _is_allowed("CMakeLists.txt", allow_patterns)
        or _is_allowed(f"CMakeLists.txt:{u.core}", allow_patterns)
        for u in _unwired
    }
    _n_unwired = sum(1 for u in _unwired if not _wiring_allowed[u.core])
    # gh-2810: ONE table drives both the exit code and which headings carry
    # it, and gh-1922: its keys are `_report.GATES`'s, which every sentence
    # about gating is read from. Each key is the heading the finding prints under, each value what
    # that heading adds to the count, so a heading that gates in one
    # setting and not another (`status_allow`, `strict_examples`) is
    # already right: its count is 0 where it does not. A heading printed
    # and absent here is advisory by construction, and `--json` reports the
    # nonzero rows as `gating` for a downstream gate (Gate A) to read.
    gating_counts = {
        "MISSING": sum(1 for e in drift if e[1] == "missing"),
        "STALE": sum(1 for e in drift if e[1] == "stale"),
        # A file `apply` moves: drift, printed under SUPERSEDED.
        "SUPERSEDED": sum(1 for e in drift if e[1] == "moved"),
        # gh-426: counted even for an allowed file (see above).
        "DROPPED": sum(1 for e in allowed if e[4]),
        "DRIFT": len(drift_entries),
        "VERSION": len(version_entries),
        "BACKEND": sum(1 for b in backend_entries if not b[2]),
        "DOC": len(manifest_doc_entries),
        "ORPHAN": len(_orphan_pg) + len(_orphan_frag),
        "DECLINED": len(_declined_bench),
        # gh-823: unconditional, not opt-in. `strict_examples` above is a
        # completeness ratchet projects legitimately differ on; this is "the
        # published constructor raises when called as documented", which is
        # not a matter of taste. The precedent is gh-777, which moved an
        # absent PyMethodDef row from `unreconciled` to `stale` so `--check`
        # fails on it — the reclassification only bites where something was
        # already wrong, and that holds here too.
        #
        # An opt-in key would mean a project that never enables it never
        # learns its signature is broken, and silence is the entire failure
        # mode this addresses. `status_allow` is the escape hatch: the check
        # stays on, the finding is visible, and an instance is exempted by
        # name with a reason.
        "KWARGS": sum(1 for e in kwargs_entries if not e[2]),
        # gh-1290: gating, on gh-823's test — the `.pyi` documents a
        # field the extension does not have.
        "RECORDS": sum(1 for e in record_entries if not e[2]),
        # gh-2538: gating on gh-823's test -- the property is documented to
        # raise and the extension never does.
        "PROPERTY STATUS": sum(1 for e in property_entries if not e[2]),
        # gh-2555: gating on gh-823's test -- the `.pyi` documents an
        # exception or warning the extension does not raise.
        "DIAGNOSTICS": sum(1 for e in diagnostic_entries if not e[2]),
        # gh-760: only under strict_examples, and printed as a sentence, not
        # a heading.
        "STRICT EXAMPLES": _wide if _strict else 0,
        # gh-806: gates, unconditionally. The failure mode is a **green** CI
        # run — a scaffold that compiles, passes and is counted while the real
        # suite sits unbuilt beside it — so a finding that did not fail the
        # gate would reproduce the exact silence it exists to break. doppler
        # carried one for weeks with CI green. `status_allow` remains the
        # escape hatch for a file a project keeps unbuilt on purpose.
        "UNBUILT": sum(1 for o in _orphans if not _orphan_allowed[o.rel]),
        # gh-2494: and an unrun benchmark, on the same argument: a target
        # that builds every time and that `jm bench` never runs is a green
        # `make bench` over rows that are silently missing.
        "UNRUN": sum(1 for u in _unrun if not _unrun_allowed[u.key]),
        # gh-785: gates, and never suppressed by `status_allow` — the same
        # rule as the gh-426 dropped symbol it sits beside, for the same
        # reason. This is content loss, and it is the *last* moment anything
        # can say so: `jm apply` does not fix this finding, it consumes it.
        # The stub it writes parses, so the next status run is clean over a
        # tree that has lost members no manifest can put back.
        "UNPARSEABLE": len(unparseable_entries),
        # gh-975: gates, unlike the OUTDATED beside it, and the difference is
        # whether the reader can do anything. An outdated create-only file is
        # jm's opinion about a file that works; a missing anchor is a write
        # that did not happen — the module has no `add_subdirectory`, so the
        # extension is not built at all — and putting the line back clears it.
        # Suppressible by name, for a project that wires its own targets and
        # means to.
        "UNANCHORED": sum(1 for e in unanchored_entries if not e[2]),
        # gh-2942: each a tree that does not build, so never suppressed --
        # as UNPARSEABLE is not.
        "UNDEFINED": len(undefined_entries),
        "FAMILY": len(family_entries),
        # gh-984: gates, on gh-975's rule — the reader can do something about
        # it. A component in no library is a write that did not happen, and
        # `jm apply` puts the line back; that is the difference from the
        # OUTDATED beside it, which is jm's opinion about a file that works.
        # Suppressible for a project that wires its own library targets.
        "UNWIRED": _n_unwired,
        # The dangling half is never suppressed, and is the sharper case: it
        # names a target cmake will not resolve, so the project does not
        # configure. There is no reading of `status_allow` under which a
        # tree that cannot build is what the author meant.
        "DANGLING": len(_dangling),
        # gh-1313: gates, and is not suppressible -- the fix is one line of
        # TOML, and a finding that can always be cleared that cheaply has no
        # business being waived instead.
        "UNEXPLAINED OPT-OUT": len(_opt_outs),
        # gh-1076: gates, and never suppressed — the same rule as the gh-442
        # default drift it sits beside, for the same reason. jm cannot tell
        # which side is stale, so there is no version of this that `apply`
        # quietly resolves; and while the two disagree, `jm regenerate` writes
        # a create() that does not compile. A project cannot mean that.
        "CTOR": len(_ctor_drift),
        # gh-2465: gates, never suppressed, for gh-1076's reasons -- and one
        # more: this one compiles, so nothing else will ever say it.
        "ORDER": len(_order_drift),
        "RENUMBER": len(_renumbered),
        # gh-2574: gates, never suppressed, for gh-1076's reasons: while
        # they disagree the binding does not compile against the header.
        "WHY": len(_why_drift),
        # gh-2581: gates, never suppressed, for gh-1076's reasons and one
        # more: the build and the tests pass over a missing guard, so this
        # is the only place it is ever said. One per member.
        "GUARD": len(guard_entries),
        # gh-2488: gates unless allowed. A file jm owns that it could not
        # compare is not a pass: passing would certify a file this run
        # never read, and the drift it may hold is the drift `--check`
        # exists to catch. Not STALE either -- nothing says `apply` would
        # change it. Re-running on a quiet tree settles it.
        "CHANGED WHILE STATUS RAN": sum(
            1 for _p, al in racing_entries if not al
        ),
    }
    assert gating_counts.keys() == _report.GATES.keys()
    drift_count = sum(gating_counts.values())

    # gh-1922: the rows `--json` reports as `gating`. DROPPED's row in the
    # table is only the allowed files, because an unallowed one is already in
    # drift_count as STALE and must not be added twice. It gates all the
    # same, so the report names it either way: Gate A records headings from
    # these rows. So they need not sum to `drift`.
    gating_rows = {k: n for k, n in gating_counts.items() if n}
    if n_dropped_files:
        gating_rows["DROPPED"] = n_dropped_files

    if as_json:
        print(
            json.dumps(
                {
                    "entries": [
                        {
                            "path": p,
                            "state": s,
                            "allowed": al,
                            "dropped_symbols": sorted(dr),
                        }
                        for (p, s, al, _, dr) in entries
                    ],
                    "param_default_drift": [
                        {
                            "object": o,
                            "param": n,
                            "manifest_default": m,
                            "header_default": h,
                        }
                        for (o, n, m, h) in drift_entries
                    ],
                    "orphan_procglobal_headers": list(_orphan_pg),
                    "declined_python_benches": list(_declined_bench),
                    "orphan_fragments": list(_orphan_frag),
                    # gh-2947: what could not be read, so was not looked at:
                    # left out of the copy status compares, and never
                    # counted as checked.
                    "unchecked": LK.unchecked(),
                    # gh-1566: the UNRECONCILED buckets, from the same
                    # classifier the text prints -- one source, two faces.
                    "unreconciled": {
                        bucket: [
                            {
                                "path": e[0],
                                "reasons": dict(
                                    sorted(
                                        unreconciled_reasons.get(
                                            e[0], {}
                                        ).items()
                                    )
                                ),
                                "binding_ahead": sorted(
                                    unreconciled_ahead.get(e[0], ())
                                ),
                            }
                            for e in rows
                        ]
                        for bucket, rows in _unreconciled_buckets(
                            unreconciled_entries,
                            unreconciled_reasons,
                            unreconciled_ahead,
                            refreshable,
                        ).items()
                    },
                    "manifest_doc_overflow": [
                        # gh-1164: `kind` distinguishes the two renderer
                        # defects — a machine reader could not tell a
                        # truncated stub from a reflowed heading without it.
                        {
                            "where": d.where,
                            "summary": d.summary,
                            "kind": d.kind,
                        }
                        for d in manifest_doc_entries
                    ],
                    # gh-1899: the Makefile of the backend the project no
                    # longer uses, which is drift, not outdated.
                    "backend": [
                        {"path": p, "backend": b, "allowed": al}
                        for (p, b, al) in backend_entries
                    ],
                    "version_drift": [
                        {
                            "path": v.rel,
                            "found": v.found,
                            "expected": v.expected,
                        }
                        for v in version_entries
                    ],
                    "record_drift": [
                        {"path": p, "detail": d, "allowed": a}
                        for (p, d, a) in record_entries
                    ],
                    "kwargs_drift": [
                        {"path": p, "detail": d, "allowed": a}
                        for (p, d, a) in kwargs_entries
                    ],
                    "property_status_drift": [
                        {"path": p, "detail": d, "allowed": a}
                        for (p, d, a) in property_entries
                    ],
                    "diagnostics_drift": [
                        {"path": p, "detail": d, "allowed": a}
                        for (p, d, a) in diagnostic_entries
                    ],
                    # gh-806: the file, why it is jm-shaped, and how much
                    # content is going unbuilt — the last of those is what
                    # tells a reader at a glance whether a scaffold displaced
                    # a real suite or an empty one.
                    "unbuilt_sources": [
                        {
                            "path": o.rel,
                            "kind": o.kind,
                            "component": o.stem,
                            "declared": o.declared,
                            "lines": o.lines,
                            "allowed": _orphan_allowed[o.rel],
                        }
                        for o in _orphans
                    ],
                    # gh-1033: whether the scan above ran at all. Without it
                    # an empty `unbuilt_sources` means either "clean" or
                    # "never looked", and a CI consumer reading this JSON has
                    # no way to tell — the same silence the gate exists to
                    # break, one layer out.
                    "unbuilt_scanned": not _orphans_unchecked,
                    # gh-2494: the defining build file, the target, and the
                    # `status_allow` key that exempts it. Covered by
                    # `unbuilt_scanned`: both scans read the same files.
                    "unrun_benches": [
                        {
                            "path": u.rel,
                            "target": u.target,
                            "key": u.key,
                            "allowed": _unrun_allowed[u.key],
                        }
                        for u in _unrun
                    ],
                    # gh-1076: both sides, so a CI consumer can say which
                    # one moved without re-deriving jm's type renderer.
                    "ctor_signature_drift": [
                        {
                            "component": d.component,
                            "function": d.fn,
                            "path": d.rel,
                            "header": d.declared,
                            "manifest": d.rendered,
                        }
                        for d in _ctor_drift
                    ],
                    # gh-2465: both orders, and where the definition is.
                    "param_order_drift": [
                        {
                            "function": d.fn,
                            "path": d.rel,
                            "line": d.line,
                            "definition": d.defined,
                            "manifest": d.rendered,
                        }
                        for d in _order_drift
                    ],
                    # gh-2574: both sides of a method's `why`.
                    "method_why_drift": [
                        {
                            "component": d.component,
                            "function": d.fn,
                            "path": d.rel,
                            "header": d.declared,
                            "manifest": d.rendered,
                        }
                        for d in _why_drift
                    ],
                    # gh-2581: a sacred fragment's member lacking a safety
                    # guard jm now emits; `guards` are `_docsync.MARKERS`
                    # labels, `why` their sentences.
                    "missing_guards": [
                        {
                            "path": p,
                            "member": m,
                            "guards": sorted(g),
                            "why": [g[k] for k in sorted(g)],
                            # What clears each: jm's own spelling of it.
                            "forms": [
                                _docsync.marker(k).form for k in sorted(g)
                            ],
                        }
                        for p, m, g in guard_entries
                    ],
                    # gh-1502: advisory, like `silent_benchmarks` below.
                    "create_example_drift": [
                        {
                            "component": e.component,
                            "path": e.rel,
                            "line": e.line,
                            "passed": e.passed,
                            "declared": e.declared,
                            # gh-2465: the two name lists, when the count
                            # agrees and the order does not; else null.
                            "order": (
                                {
                                    "passed": e.order[0],
                                    "declared": e.order[1],
                                }
                                if e.order is not None
                                else None
                            ),
                        }
                        for e in _example_drift
                    ],
                    # gh-2954: advisory, as `create_example_drift`.
                    "unlinked_includes": [
                        {
                            "path": p,
                            "line": ln,
                            "dependency": d or None,
                            "header": h or None,
                        }
                        for p, ln, d, _why, h in _unlinked
                    ],
                    # gh-3003: advisory, as `unlinked_includes`.
                    "omitted_headers": [
                        {"param": w, "header": h, "type": t, "path": p}
                        for w, h, t, p, _note in _omitted
                    ],
                    "unparseable_stubs": [
                        {
                            "path": p,
                            "line": ln,
                            "error": msg,
                            "hand_owned_at_risk": names,
                        }
                        for (p, ln, msg, names) in unparseable_entries
                    ],
                    "silent_benchmarks": [
                        {
                            "path": s.rel,
                            "component": s.component,
                            "methods": s.methods,
                        }
                        for s in _silent
                    ],
                    # gh-949: create-only files whose content is jm's and is
                    # behind. Reported, never counted — `jm apply` will not
                    # rewrite a create-only file, so gating on this would
                    # fail a CI run with no command that clears it.
                    "outdated": [
                        {"path": p, "allowed": a}
                        for (p, a) in outdated_entries
                    ],
                    # gh-1641: a CRLF checkout of a current file. Never
                    # counted, and never `allowed`: there is nothing to allow.
                    "line_endings": list(eol_entries),
                    # gh-2488: replay-changed files written while status
                    # ran; counted unless allowed. Re-run.
                    "changed_during_run": [
                        {"path": p, "allowed": a} for (p, a) in racing_entries
                    ],
                    # gh-1459/gh-1471: root-template fixes the project's
                    # root CMakeLists.txt lacks. Reported, never counted, on
                    # `outdated`'s reasoning: the file is the author's.
                    # gh-1589: packaging templates jm does not own and that
                    # differ from today's render. Advisory, like root_cmake.
                    "packaging": [
                        {"path": v.path, "lost": list(v.lost), "allowed": a}
                        for (v, a) in packaging_entries
                    ],
                    "root_cmake": [
                        {
                            "fix": f.key,
                            "issue": f.issue,
                            "platform": f.platform,
                            "missing": f.missing,
                            "allowed": a,
                        }
                        for (f, a) in root_fixes
                    ],
                    # gh-975: a splice anchor jm renders and the file lacks,
                    # so the wiring it carries was never written. Counted,
                    # unlike `outdated` above — see `drift_count`.
                    "unanchored": [
                        {"path": p, "anchor": a, "allowed": al}
                        for (p, a, al) in unanchored_entries
                    ],
                    # gh-2942: a missing definition beside extra core
                    # sources, and a family invocation jm cannot sync.
                    "undefined": [
                        {"path": p, "symbols": m, "extra_sources": x}
                        for (p, m, x) in undefined_entries
                    ],
                    "family": [
                        {"path": p, "problem": pr.lstrip(": ")}
                        for (p, pr) in family_entries
                    ],
                    # gh-984: a component whose `_core` is folded into no
                    # combined C library, so its public header ships and its
                    # symbols do not. `targets` names the libraries it is
                    # missing from — a core in the shared one and not the
                    # static archive is the half-wired state gh-981 left.
                    "unwired_cores": [
                        {
                            "core": u.core,
                            "component": u.component,
                            "targets": list(u.targets),
                            "allowed": _wiring_allowed[u.core],
                            # gh-1626: whether `jm apply` clears it, read
                            # from the replay, as the text's advice is.
                            "apply_wires": u.core in _apply_wires,
                        }
                        for u in _unwired
                    ],
                    # gh-984: the mirror — wiring naming a core no component
                    # declares. Never `allowed`: cmake will not resolve it, so
                    # the project does not configure.
                    "dangling_wiring": [
                        {"core": d.core, "targets": list(d.targets)}
                        for d in _dangling
                    ],
                    # gh-1313
                    "no_generate_reason": [
                        {"module": m, "problem": p} for m, p in _opt_outs
                    ],
                    # gh-1117: cores linked into >1 extension module, so
                    # each `.so` holds its own copy of their file-scope
                    # state. Always emitted here even though the human report
                    # is opt-in: a machine reader can filter to the cores it
                    # cares about, which is exactly what a person scanning 45
                    # lines cannot do.
                    "shared_cores": [
                        {"core": sc.core, "modules": list(sc.modules)}
                        for sc in _shared
                    ],
                    # gh-1685: a note, like the one below; always
                    # emitted, the rule is true with or without a prefix.
                    "backings": [
                        {"module": m, "backing": b, "rule": r}
                        for m, b, r in _backings
                    ],
                    # gh-2680: a note, so it appears here and in no count.
                    "undeclared_max_out_fn": [
                        {"object": o, "method": n, "max_out_fn": f}
                        for (o, n, f) in undeclared_mo_entries
                    ],
                    # gh-921: a note, so it appears here and in no count.
                    "inert_pass_capacity": [
                        {"object": o, "method": n, "c_function": f}
                        for (o, n, f) in inert_cap_entries
                    ],
                    # gh-2629: a note, so it appears here and in no count.
                    "ci_pythons_unlocated": [
                        {"reason": w, "allowed": al}
                        for (w, al) in _ci_unlocated
                    ],
                    "ok": ok_count,
                    "drift": drift_count,
                    # gh-2810: the headings that carry the exit, from the
                    # table drift_count is summed from (DROPPED: see above).
                    # gh-2941: each enum renumbered against jm's record.
                    "renumber": [
                        {"enum": r.name, "applied": r.recorded, "now": r.now}
                        for r in _renumbered
                    ],
                    "gating": gating_rows,
                    "dropped_files": n_dropped_files,
                },
                indent=2,
            )
        )
        return drift_count

    # gh-1619: MISSING and STALE print under --check too. They are what
    # the exit code counts, and `--check` is the command a downstream CI
    # runs, so a failure that named no file sent the reader off to
    # reproduce it locally. The advisory listings below stay collapsed,
    # which is what the collapse is for.
    missing = [e for e in drift if e[1] == "missing"]
    stale = [e for e in drift if e[1] == "stale"]

    # gh-1337: split by WHO OWNS the file, because `apply` does two
    # different things and one header cannot describe both. Printed
    # together, the old wording contradicted itself inside a single
    # screen -- "`jm apply` will rewrite from the manifest" above a
    # list containing `_core.c`, then "your _core.c is kept" two
    # lines below it, then "apply never changes it" in the footer.
    #
    # Ownership is `_createonly`'s question and it already answers
    # it; asking it a second way here is how the two would drift.
    def _is_yours(entry) -> bool:
        # Unclassified falls to the glue wording: a false "jm will
        # rewrite this" sends the reader to look, while a false
        # "yours, apply only adds" tells them not to.
        rule = _createonly.classify(Path(entry[0]).as_posix(), root)
        return rule is not None and rule.kind == _createonly.AUTHOR

    # gh-1628: computed out here, not inside the listing below, because
    # the summary footer about `_core.c` is decided by this same list. It
    # used to print on ANY drift, so a glue-only change ended with a
    # sentence about a file the report did not contain.
    _sacred = [e for e in stale if _is_yours(e)]
    _glue = [e for e in stale if not _is_yours(e)]
    if missing:
        print(f"MISSING ({len(missing)}) — `jm apply` will create:")
        for p, _, _, _, _ in missing:
            print(f"  + {p}")
        print()
    if stale:

        def _emit(entries):
            for p, _, _, diff, _ in entries:
                print(f"  ~ {p}")
                if diff:
                    print("".join(f"    {ln}" for ln in diff.splitlines(True)))

        if _glue:
            print(
                f"STALE ({len(_glue)}) — `jm apply` will rewrite "
                "from the manifest:"
            )
            _emit(_glue)
            print("  Run `jm apply` to sync.")
            print()
        if _sacred:
            # Not "will rewrite", and not "never changes" either: apply
            # APPENDS a definition the manifest declares and the file
            # does not have (gh-1294), and takes back an include jm itself
            # tagged (gh-2954). It never edits or removes a line the author
            # wrote. Saying either absolute was wrong in one direction or
            # the other.
            print(
                f"STALE ({len(_sacred)}) — yours; `jm apply` will ADD "
                "a missing definition and take back an include it tagged, "
                "never rewrite what you wrote:"
            )
            _emit(_sacred)
            print(
                "  Run `jm apply` to splice in what is missing, or "
                "`jm regenerate <component>` to rebuild from the "
                "manifest (discards your edits)."
            )
            print()
    if not check:
        if unreconciled_entries:
            print(
                f"UNRECONCILED ({len(unreconciled_entries)}) — `jm apply` "
                "reconciles these in place, but not wholesale:"
            )
            # gh-848: split by WHY, because the two halves want opposite
            # actions and a single list made the actionable ones invisible.
            # gh-1447 ask 3: a fragment whose binding is AHEAD of the
            # manifest is not "a fix sitting undelivered" -- deleting it
            # deletes a feature. doppler's `Resampler.execute_ctrl` took an
            # `out=` (`"OO|O"`) its manifest never declared, and the advice
            # below was to delete the file. One ahead member is enough to
            # make that advice wrong for the whole file.
            _buckets = _unreconciled_buckets(
                unreconciled_entries,
                unreconciled_reasons,
                unreconciled_ahead,
                refreshable,
            )
            _actionable = _buckets["actionable"]
            _ahead = _buckets["binding_ahead"]
            _refreshable = _buckets["apply_fixes"]
            _authored = _buckets["unexplained"]
            if _actionable:
                print(
                    f"  ACTIONABLE ({len(_actionable)}) — the manifest moved "
                    "and these did not, so a fix is\n"
                    "  sitting undelivered. Delete the file and re-run `jm "
                    "apply` to receive it\n"
                    "  (any hand-written body in it is lost)."
                )
                for p_, _, _, diff, _ in _actionable:
                    print(f"    {_report.bullet('UNRECONCILED')} {p_}")
                    _ul = _unit_line(unreconciled_units.get(p_))
                    if _ul:
                        print(_ul)
                    for _member in sorted(unreconciled_reasons[p_]):
                        print(f"        {unreconciled_reasons[p_][_member]}")
                    if diff and show_diff:
                        print(
                            "".join(
                                f"      {ln}" for ln in diff.splitlines(True)
                            )
                        )
            if _ahead:
                print(
                    f"  BINDING AHEAD ({len(_ahead)}) — the binding accepts "
                    "arguments the manifest does not\n"
                    "  declare, so the MANIFEST is behind, not the file. Do "
                    "not delete it: a\n"
                    "  re-render would remove those arguments. Declare them "
                    "in just-makeit.toml\n"
                    "  (e.g. an `out=` buffer is `variable_output = true` on "
                    "the method), or keep\n"
                    "  the file as it is."
                )
                for p_, _, _, diff, _ in _ahead:
                    print(f"    {_report.bullet('UNRECONCILED')} {p_}")
                    _ul = _unit_line(unreconciled_units.get(p_))
                    if _ul:
                        print(_ul)
                    for _member in sorted(unreconciled_reasons[p_]):
                        _tag = (
                            "  (binding ahead)"
                            if _member in unreconciled_ahead[p_]
                            else ""
                        )
                        print(
                            f"        {unreconciled_reasons[p_][_member]}"
                            f"{_tag}"
                        )
                    if diff and show_diff:
                        print(
                            "".join(
                                f"      {ln}" for ln in diff.splitlines(True)
                            )
                        )
            if _refreshable:
                print(
                    f"  APPLY FIXES THESE ({len(_refreshable)}) — `jm apply` "
                    "rewrites these in place, member by\n"
                    "  member: docstrings the manifest or a header moved, a "
                    "binding the manifest\n"
                    "  gained, `*_max_out` arity. Run `jm apply`. Nothing "
                    "hand-written is lost —\n"
                    "  that is what makes it in-place rather than the delete "
                    "above."
                )
                for p_, _, _, diff, _ in _refreshable:
                    print(f"    ~ {p_}")
                    _ul = _unit_line(unreconciled_units.get(p_))
                    if _ul:
                        print(_ul)
                    if diff and show_diff:
                        print(
                            "".join(
                                f"      {ln}" for ln in diff.splitlines(True)
                            )
                        )
            if _authored:
                print(
                    f"  UNEXPLAINED ({len(_authored)}) — these differ "
                    "from a fresh render and jm\n"
                    "  cannot tell why. A hand-written body reads like "
                    "this; so does a fragment\n"
                    "  rendered before a codegen change jm no longer has a "
                    "marker for.\n"
                    "  To see which: copy the file aside, delete it, `jm "
                    "apply`, and diff."
                )
                # Paths stay listed. Suppressing them was the first cut, and
                # `test_an_edited_fragment_is_reported` (gh-767) caught it:
                # a project with ONE unreconciled fragment needs to know
                # which. What made the old report wallpaper was the absence
                # of a reason, not the presence of a path — so the split and
                # the reasons are the fix, and hiding evidence is not.
                for p_, _, _, diff, _ in _authored:
                    print(f"    {_report.bullet('UNRECONCILED')} {p_}")
                    _ul = _unit_line(unreconciled_units.get(p_))
                    if _ul:
                        print(_ul)
                    if diff and show_diff:
                        print(
                            "".join(
                                f"      {ln}" for ln in diff.splitlines(True)
                            )
                        )
            print(
                "  What apply will not do is re-render a wrapper body — those "
                "are yours, and\n"
                "  gh-770 is what keeps a hand-written one through a "
                "regeneration. So a body\n"
                "  that no longer matches the manifest is reported (see the "
                "`warning:` lines\n"
                "  above) and left alone."
            )
            print(f"  {_report.verdict('UNRECONCILED')}")
            print(
                "  A fragment listed here can also have a finding under a "
                "heading of its\n"
                "  own, such as GUARD (gh-2581) or KWARGS."
            )
            print()
        if allowed:
            print(f"ALLOWED ({len(allowed)}) — known deviations:")
            for p, st, _, _, _ in allowed:
                print(f"  {'+' if st == 'missing' else '~'} {p}")
            print(f"  {_report.verdict('ALLOWED')}")
            if any(e[4] for e in allowed):
                print("  A symbol one of them drops is listed under DROPPED.")
            print()

        # gh-830: an entry that matches no managed file at all. Unambiguous
        # and safe to report on its own — a rename or a deleted component
        # leaves the pattern behind, and nothing ever said so, which is the
        # failure gh-823 is about one level up: an exemption outliving its
        # cause, keeping a check switched off for a file nobody is thinking
        # about any more.
        #
        # Deliberately NOT the other shape — a pattern matching files, none
        # of which currently deviate. That one *looks* stale and often is
        # not: a glob covering a directory is doing its job by matching clean
        # files, and a pattern kept ahead of a known-coming change is
        # legitimate. Reporting it needs an answer to what `status_allow` is
        # FOR — a burn-down list you are expected to empty, or a standing
        # statement about files the gate does not govern — and those want
        # different reports. That question is still open on gh-830.
        #
        # Manifest entries only. A `--allow` on the command line was typed by
        # the person reading this output, and a CI job passing a defensive
        # one for a file that does not exist yet is not carrying a stale
        # exemption.
        _manifest_allow = C.status_allow(cfg)
        # gh-991: a `CMakeLists.txt:<core>` entry is a FINDING key, not a path.
        # It can never match a managed file, so every working per-component
        # wiring exemption was reported as suppressing nothing — in the same
        # run that printed `[status_allow]` beside the finding it was
        # suppressing. Both cannot be true, and the advice was wrong in the
        # destructive direction: the message says a leftover pattern "keeps
        # every check off", so the reader deletes it, and the one spelling
        # that DOES match a managed file is the blanket `CMakeLists.txt`
        # gh-984 exists to avoid. Following the advice would have re-opened
        # gh-981 on the project that reported this.
        #
        # Validated rather than merely skipped: an entry naming a core no
        # component declares is the genuinely stale case, and still reported.
        _wiring_keys = {
            f"CMakeLists.txt:{core}"
            for core in _libwiring.declared_cores(root)
        }
        # gh-2494: an unrun benchmark's `<build file>:<target>` key is a
        # finding key too, and the same false "stale" would follow. Matched
        # through `_is_allowed`, as the finding itself is, so a glob that
        # suppresses an unrun target is not also called stale.
        _unrun_keys = [u.key for u in _unrun]
        _unmatched = [
            pat
            for pat in _manifest_allow
            if pat not in _wiring_keys
            and not any(_is_allowed(k, [pat]) for k in _unrun_keys)
            and not any(_is_allowed(f, [pat]) for f in managed_paths)
        ]
        if _unmatched:
            print(
                f"STALE ALLOW ({len(_unmatched)}) — `status_allow` "
                "entries matching no managed file:"
            )
            for pat in _unmatched:
                print(f"  ? {pat}")
            print(
                "  Nothing in the project matches these, so they suppress "
                "nothing. A renamed or\n"
                "  deleted component leaves the pattern behind, and it then "
                "keeps every check off\n"
                "  for whatever path later happens to match it."
            )
            print(f"  {_report.verdict('STALE ALLOW')}")
            print()

    # gh-426: printed regardless of --check — this is the one section meant
    # to be impossible to miss, unlike the listings above which --check
    # deliberately collapses to a one-line summary.
    if dropped_entries:
        print(
            f"DROPPED ({n_dropped_files}) — hand-written .pyi symbol(s) "
            "vanished with no manifest trace:"
        )
        for p, _, al, _, dropped in dropped_entries:
            tag = " [status_allow]" if al else ""
            print(f"  ! {p}{tag}")
            for name in sorted(dropped):
                print(f"      - {name}")
        print(
            "  A method/class with zero manifest declaration silently"
            " disappears on regen — see gh-426."
        )
        print(f"  {_report.verdict('DROPPED')}")
        print()

    # gh-949: printed regardless of --check, and that is the entire feature.
    # The reported scenario is a reader running `status --check` *before*
    # migrating, seeing OK, and concluding there is nothing to do; collapsing
    # this into the summary line would reproduce it with extra steps.
    if backend_entries:
        cur = C.build_system(cfg)
        print(
            f"BACKEND ({len(backend_entries)}) — the Makefile is the "
            f"{backend_entries[0][1]} backend's, but [project] build is "
            f"{cur!r}:"
        )
        for p, _b, al in backend_entries:
            tag = " [status_allow]" if al else ""
            print(f"  ! {p}{tag}")
        print(
            "  `jm apply` replaces it with the "
            f"{cur} backend's Makefile. gh-1899.\n"
            "  `drift` has one for each heading a file shows under, so one"
            " mismatch\n"
            "  adds to STALE and to BACKEND: it is not a number of files.\n"
        )
    if outdated_entries:
        print(
            f"OUTDATED ({len(outdated_entries)}) — create-only file(s) "
            "behind jm's current version:"
        )
        for p, al in outdated_entries:
            tag = " [status_allow]" if al else ""
            print(f"  ↑ {p}{tag}")
        print(
            "  jm owns the content of these and ships a newer one, but"
            " `apply` will NOT\n"
            "  rewrite a create-only file — adopting it is your call, and"
            " your own edits\n"
            "  to it are here too. Diff before replacing; see"
            " docs/upgrading.md."
        )
        print(f"  {_report.verdict('OUTDATED')}")
        print()

    # gh-2488: printed under --check too: it can fail the gate, and the
    # paths are what tells a CI reader which tool was writing.
    if racing_entries:
        print(
            f"CHANGED WHILE STATUS RAN ({len(racing_entries)}) — written"
            " after status read the project:"
        )
        for p, al in racing_entries:
            note = _report.allowed_note("CHANGED WHILE STATUS RAN")
            print(f"  ? {p}" + (f"  {note}" if al else ""))
        print(
            "  jm's replay would change these, but each was rewritten"
            " before status could\n"
            "  compare it, so this run cannot say whether it drifted."
            " Re-run `jm status`\n"
            "  once nothing is writing to the project. Not STALE."
        )
        print(f"  {_report.verdict('CHANGED WHILE STATUS RAN')}")
        print()

    # gh-1641: printed under --check too, because the reader it is for is a
    # Windows CI log -- but only the count there, not one line per file: a
    # clone without the attributes file has every managed file in it.
    if eol_entries:
        print(
            f"LINE ENDINGS ({len(eol_entries)}) — differ from jm's render"
            " only in CRLF vs LF:"
        )
        if not check:
            for p in eol_entries:
                print(f"  ≈ {p}")
        print(
            "  The content is current, and nothing the build runs reads"
            " them differently.\n"
            "  A Windows checkout writes CRLF unless the project's"
            " .gitattributes says\n"
            "  `eol=lf`: `jm new` writes one, and `jm apply` adds it to an"
            " older project.\n"
            "  `jm apply` rewrites the files it regenerates as LF; see"
            " docs/windows.md."
        )
        print(f"  {_report.verdict('LINE ENDINGS')}")
        print()

    # gh-1459/gh-1471: printed regardless of --check, for OUTDATED's reason
    # -- a reader running `status --check` before an upgrade must not see OK
    # and conclude the root file has nothing to receive. Not counted: the
    # file is the author's, and `apply` will not write these.
    if root_fixes:
        print(
            f"ROOT CMAKE ({len(root_fixes)}) — fixes jm's root CMakeLists.txt "
            "template carries that yours lacks:"
        )
        for f, al in root_fixes:
            tag = " [status_allow]" if al else ""
            where = "" if f.platform == "all" else f" [{f.platform}]"
            print(f"  ↑ {f.key} ({f.issue}){where}: {f.missing}{tag}")
        print(
            "  Outside its marked blocks the root CMakeLists.txt is yours, so"
            " `apply` will\n"
            "  not add these. `jm status --diff` prints it against today's"
            " render to merge\n"
            "  from. A fix you do not want: name it in [project] status_allow"
            " as\n"
            "  `CMakeLists.txt:<fix>`."
        )
        print(f"  {_report.verdict('ROOT CMAKE')}")
        if root_render is not None:
            _real = _textio.lf((root / "CMakeLists.txt").read_bytes())
            print(_unified_diff(_real, root_render, "CMakeLists.txt"), end="")
        print()

    # gh-2629: a CI whose Pythons jm cannot locate is a CI the `apply`
    # replay above never rewrites, so it would never read STALE however far
    # its list falls behind the classifiers. Printed regardless of --check,
    # for ROOT CMAKE's reason; not counted, because a workflow that computes
    # its matrix itself (doppler's `fromJSON`) is a legitimate one.
    if _ci_unlocated:
        print(
            f"CI PYTHONS ({len(_ci_unlocated)}) — a CI whose Python list jm"
            " cannot keep:"
        )
        for why, al in _ci_unlocated:
            tag = " [status_allow]" if al else ""
            print(f"  ? {why}{tag}")
        print(f"  {_report.verdict('CI PYTHONS')}")
        print()

    # gh-1589: printed regardless of --check, for ROOT CMAKE's reason.
    if packaging_entries:
        print(
            f"PACKAGING ({len(packaging_entries)}) — packaging template(s)"
            " jm does not own, behind today's render:"
        )
        for v, al in packaging_entries:
            tag = " [status_allow]" if al else ""
            drops = f" ({len(v.lost)} line(s) of yours?)" if v.lost else ""
            print(f"  ↑ {v.path}{drops}{tag}")
        print(
            "  Without the `# jm:generated` line `apply` never renders these,"
            " so no\n"
            "  packaging fix reaches them. `jm adopt --packaging --check`"
            " shows each\n"
            "  diff; `jm adopt --packaging` hands them to jm."
        )
        print(f"  {_report.verdict('PACKAGING')}")
        print()

    # gh-1576: a `find_packages` dependency the installed `.pc` cannot name.
    # A CMake package name maps to no pkg-config module, so jm will not guess
    # one -- the author states it. Until then a pkg-config consumer misses the
    # dependency's Cflags (a jm header may include its headers) and, linking
    # static, its libs. Advisory, like ROOT CMAKE: the project works through
    # find_package either way.
    _unnamed = [
        e.name
        for e in C.find_package_entries(cfg)
        if not (e.pkg_config or e.libs_private or e.cflags)
    ]
    if _unnamed:
        print(
            f"PKG-CONFIG ({len(_unnamed)}) — find_packages dependencies the"
            " installed .pc cannot name:"
        )
        for name in _unnamed:
            print(f"  ~ {name}")
        print(
            "  A CMake package name says nothing about its pkg-config module,"
            " so a\n"
            "  pkg-config consumer of the installed project gets no Cflags"
            " for these and,\n"
            "  linking static, no libs. Say which: in [project] find_packages"
            " write\n"
            '  { name = "<Pkg>", pkg_config = "<module>" }, or, when it ships'
            " no .pc,\n"
            '  libs_private = "<link flags>" and cflags = "<compile flags>".'
        )
        print(f"  {_report.verdict('PKG-CONFIG')}")
        print()

    # gh-975: printed on both paths for OUTDATED's reason, and counted for the
    # opposite one — this is a write that did not happen, not an opinion about
    # a file that works.
    # gh-2942: what `apply` warned about and left, each a tree that does
    # not build.
    if undefined_entries:
        print(
            f"UNDEFINED ({len(undefined_entries)}) — declared and called, "
            "defined nowhere jm can read:"
        )
        for p, missing, extra in undefined_entries:
            print(f"  ! {p}: {', '.join(f'{n}()' for n in missing)}")
            print(f"      its core also compiles {', '.join(extra)}")
        print(
            "  The binding calls each, so the extension does not link. jm"
            " does not append\n"
            "  a body while the library compiles sources it cannot read --"
            " one may define\n"
            "  it, and a second definition is worse. Write it yourself, or"
            " put the source\n"
            "  that defines it in the component's directory."
        )
        print(f"  {_report.verdict('UNDEFINED')}")
        print()
    if family_entries:
        print(
            f"FAMILY ({len(family_entries)}) — a family invocation jm cannot"
            " keep in sync:"
        )
        for p, problem in family_entries:
            print(f"  ! {p}{problem}")
        print(
            "  The header does not compile as it stands, and `apply` leaves"
            " it alone until\n"
            "  exactly one closed invocation is there."
        )
        print(f"  {_report.verdict('FAMILY')}")
        print()
    if unanchored_entries:
        print(
            f"UNANCHORED ({len(unanchored_entries)}) — jm cannot write into "
            "these; the wiring is missing:"
        )
        for p, anchor, al in unanchored_entries:
            tag = " [status_allow]" if al else ""
            print(f"  ⚓ {p}: no `{anchor}` line{tag}")
        print(
            "  jm splices in after that line and treats its absence as"
            " nothing to do, so\n"
            "  what belongs there was never written — a module with no"
            " add_subdirectory()\n"
            "  is not built at all. Put the line back (jm's scaffold has it"
            " after\n"
            "  `enable_testing()`), or keep that wiring yourself and name the"
            " file in\n"
            "  [project] status_allow."
        )
        print()

    # gh-984: printed on both paths, like UNANCHORED and UNBUILT above, and
    # for the same reason sharpened one more turn — there is nothing wrong
    # anywhere a reader would think to look. The component compiles, the
    # extension imports, `ctest` passes, and the header installs; the symbol
    # is simply in no library, and the first report comes from a C consumer
    # weeks later.
    if _unwired:
        print(
            f"UNWIRED ({len(_unwired)}) — component core(s) folded into no C "
            "library:"
        )
        for u in _unwired:
            tag = " [status_allow]" if _wiring_allowed[u.core] else ""
            print(
                f"  ⊘ {u.core} ({INC.src_dir(u.component, cfg)}) — missing from "
                f"{', '.join(u.targets)}{tag}"
            )
        # gh-1626: the advice is per core, from the replay -- what apply
        # DID to a copy of this tree, and what its render wires. `apply`
        # writes only an `add_subdirectory` for a `no_generate` module or a
        # c_dep, so telling that author it would fix the wiring sent them
        # to re-run a command that never would, `--check` red forever.
        _apply_fixes = [u.core for u in _unwired if u.core in _apply_wires]
        _unplaced = [
            u.core
            for u in _unwired
            if u.core not in _apply_wires and u.core in _jm_renders_wiring
        ]
        _yours = [
            u
            for u in _unwired
            if u.core not in _apply_wires and u.core not in _jm_renders_wiring
        ]
        _why = (
            "  These build, and their symbols ship in neither lib<pkg>.so nor"
            " lib<pkg>.a,\n"
            "  so the installed header declares functions a C consumer cannot"
            " link. Python\n"
            "  is unaffected — the extension links each core directly — which"
            " is why this\n"
            "  goes unnoticed."
        )
        _keep_out_rest = (
            "core out of the library on purpose by naming"
            " `CMakeLists.txt:<core>` in\n"
            "  [project] status_allow; naming `CMakeLists.txt` itself exempts"
            " every core,\n"
            "  for a project that links its cores its own way."
        )
        _keep_out = f"Keep a\n  {_keep_out_rest}"
        if len(_apply_fixes) == len(_unwired):
            # Every core is one apply wires: the paragraph as it always read.
            print(
                f"{_why} `jm apply` writes the missing target_sources() "
                f"line. {_keep_out}"
            )
        else:
            print(_why)
            if _apply_fixes:
                print(
                    "  `jm apply` writes the missing target_sources() line"
                    f" for {', '.join(_apply_fixes)}."
                )
            if _unplaced:
                print(
                    "  `jm apply` renders the line for "
                    f"{', '.join(_unplaced)} but cannot place it in this\n"
                    "  CMakeLists.txt, so re-running it will not clear this"
                    + (
                        " until the UNANCHORED line above is restored."
                        if unanchored_entries
                        else "."
                    )
                )
            # Where to write it: the root. Not directly beneath an
            # `add_subdirectory()`: `_libwiring.SUBDIR_BLOCK` lifts that run
            # as jm's, so a `<X>_core` line there is deleted by the next
            # apply.
            for u in _yours:
                print(
                    f"  `jm apply` writes no line for {u.core}, so re-running"
                    " it will not clear this.\n"
                    "  Add these to the root CMakeLists.txt yourself -- not"
                    " directly beneath an\n"
                    "  add_subdirectory() line, which apply rewrites:"
                )
                for _t in u.targets:
                    print(f"    {_libwiring.wiring_line(_t, u.core).rstrip()}")
            print(f"  Keep a {_keep_out_rest}")
        print()

    # gh-984: the mirror, and the one finding here that stops the build
    # outright rather than quietly shipping less than it claims.
    if _dangling:
        print(
            f"DANGLING ({len(_dangling)}) — C library wiring naming a core "
            "that is gone:"
        )
        for d in _dangling:
            print(f"  ⊗ {d.core} — named by {', '.join(d.targets)}")
        print(
            "  cmake resolves $<TARGET_OBJECTS:> at CONFIGURE time, so this"
            " project does\n"
            "  not build at all. `jm apply` drops the line. There is no"
            " reading of\n"
            "  status_allow under which an unconfigurable tree is intended."
        )
        print(f"  {_report.verdict('DANGLING')}")
        print()

    # gh-1313: printed on both paths, like the rest of the gating findings.
    if _opt_outs:
        print(
            f"UNEXPLAINED OPT-OUT ({len(_opt_outs)}) — `no_generate` must say"
            " why:"
        )
        for m, p in _opt_outs:
            if p == "unexplained":
                print(f"  ? [module.{m}] no_generate, and no reason given")
            else:
                print(
                    f"  ? [module.{m}] no_generate_reason, but the module is"
                    " not no_generate"
                )
        print(
            '  Add `no_generate_reason = "..."` saying which it is: a shape'
            " jm cannot\n"
            "  express (name the issue that would change it), or a module"
            " nobody has\n"
            "  migrated yet. The two want opposite treatment and read the same"
            " without it.\n"
            "  A reason on a module that generates again is stale: delete it."
        )
        print(f"  {_report.verdict('UNEXPLAINED OPT-OUT')}")
        print()

    # gh-1685: uncounted, and only under a prefix -- without one both
    # readings spell the same symbols, so there is no fork to show. A note,
    # not a finding: collapsed under --check like gh-921's, which is what
    # a downstream CI reads (gh-1443's ratchet counts every heading there).
    if _backings and _csym.prefix(cfg) is not None and not check:
        print(
            f"BACKINGS ({len(_backings)}) — how each capsule / composer"
            " `backing` spells its C API under c_prefix:"
        )
        for m, b, r in _backings:
            print(f"  · [module.{m}] backing = {b!r}: {r}")
        print(
            "  A backing that names a jm component follows that component's"
            " symbols;\n"
            "  any other is author-named and used exactly as written."
        )
        print()

    # gh-1117: opt-in, uncounted. See the `shared_cores` note in this
    # function's docstring for why it is both.
    if shared_cores and _shared:
        print(
            f"SHARED CORES ({len(_shared)}) — component core(s) statically "
            "linked into more than one extension module:"
        )
        for sc in _shared:
            print(f"  ◆ {sc.core} — {', '.join(sc.modules)}")
        print(
            "  CPython imports extensions RTLD_LOCAL, so each .so holds its"
            " OWN copy of every\n"
            "  file-scope `static` in these cores. For a pure kernel that is"
            " correct, and is\n"
            "  what the OBJECT-library wiring is for. For a primitive whose"
            " contract is\n"
            "  one-per-process it is silently wrong: a flag set through one"
            " module is not the\n"
            "  flag another module reads.\n"
            "  jm reports the linkage it owns. It does not read your C to"
            " guess which of these\n"
            "  is which."
        )
        print()

    # gh-1076: printed under --check too (it is counted, so the exit code
    # already carries it, and a reader who sees only the summary line has no
    # way to learn WHICH side to move).
    if _ctor_drift:
        print(
            f"CTOR ({len(_ctor_drift)}) — a constructor differs between the "
            "header and the manifest:"
        )
        for d in _ctor_drift:
            print(f"  ! {d.rel}")
            # gh-2552: the constructor compared -- a `create_fn`, a view's.
            print(f"      header:   {d.fn}({d.declared})")
            print(f"      manifest: {d.fn}({d.rendered})")
            # gh-3005: a view's side is known, and what to paste.
            if d.view:
                print(textwrap.indent(d.view_remedy(), "      "))
        if any(not d.view for d in _ctor_drift):
            print(
                "  jm injects that declaration, so this is jm checking what it"
                " wrote. It cannot\n"
                "  tell which side is stale — fix one to match: while they"
                " disagree,\n"
                "  `jm regenerate` emits a create() that does not compile."
                " See gh-1076."
            )
        else:
            print("  See gh-1076.")
        print(f"  {_report.verdict('CTOR')}")
        print()

    # gh-2574: printed under --check too, for gh-1076's reason above.
    if _why_drift:
        print(
            f"WHY ({len(_why_drift)}) — a method's trailing `int *status`"
            " / `const char **why`\n  differs between your C and the"
            " manifest:"
        )
        for d in _why_drift:
            print(f"  ! {d.rel}")
            print(f"      {d.side + ':':<10}{d.fn}({d.declared})")
            print(f"      manifest: {d.fn}({d.rendered})")
        print(
            "  The binding passes what the manifest says, and C that does not"
            " take it\n"
            "  does not compile. `apply` never rewrites a module object's"
            " declaration, nor\n"
            "  any definition. Edit the declaration and its definition to"
            " match, or drop\n  `why` / `status_out`.\n"
            "  See gh-2574, gh-2584, gh-2588."
        )
        print(f"  {_report.verdict('WHY')}")
        print()

    # gh-2581: printed under --check too, for gh-1076's reason above.
    if guard_entries:
        print(
            f"GUARD ({len(guard_entries)}) — a binding fragment's member lacks"
            " a safety guard jm now emits:"
        )
        for p, m, g in guard_entries:
            print(f"  ! {p}: {m}")
            for k in sorted(g):
                print(f"      {k}: {g[k]}")
                _form = _docsync.marker(k).form
                if _form:
                    print(f"        jm's form: {_form}")
        print(
            "  The fragment is yours, so `apply` keeps its body and never adds"
            " a guard to it.\n"
            "  A finding clears when the member carries jm's own form of the"
            " guard, shown\n"
            "  above. Re-render the fragment: `jm adopt --check` says whether"
            " jm can take\n"
            "  it over (`jm adopt <obj>`, after which `apply` renders it"
            " whole), or delete\n"
            "  the file and re-run `jm apply` (any hand-written body in it is"
            " lost). Or\n"
            "  write the guard by hand in that form (`jm status --diff` shows"
            " jm's render).\n"
            "  An equivalent spelled another way is not recognised yet"
            " (gh-2589).\n"
            "  See gh-2581."
        )
        print(f"  {_report.verdict('GUARD')}")
        print()

    # gh-2941: an enum whose order moved off jm's record by more than an
    # append -- `apply` refuses it, and this is the same comparison.
    if _renumbered:
        print(
            f"RENUMBER ({len(_renumbered)}) — an [[enum]]'s order moved off"
            " the one jm last applied:"
        )
        for r in _renumbered:
            print(f"  ! [[enum]] {r.name}")
            print(f"      applied: {', '.join(r.recorded)}")
            print(f"      now:     {', '.join(r.now)}")
        print(
            "  Position is the C int, so every value already stored means"
            " another choice.\n"
            "  `jm apply` refuses until the order is its record's or an"
            " append to it, or the\n"
            "  values are bound to C constants (`enumerators`, gh-1450). To"
            " renumber on\n"
            "  purpose, run `jm apply --renumber <enum>`. See gh-2941."
        )
        print(
            textwrap.fill(
                C.ENUMERATORS_RERENDER,
                width=76,
                initial_indent="  ",
                subsequent_indent="  ",
                break_on_hyphens=False,
            )
        )
        print(f"  {_report.verdict('RENUMBER')}")
        print()
    # gh-2465: printed under --check too, for gh-1076's reason above.
    if _order_drift:
        print(
            f"ORDER ({len(_order_drift)}) — a definition takes the manifest's"
            " parameters in another order:"
        )
        for d in _order_drift:
            print(f"  ! {d.rel}:{d.line}")
            print(f"      definition: {d.fn}({d.defined})")
            print(f"      manifest:   {d.fn}({d.rendered})")
        print(
            "  The same types, so C compiles every call and a caller following"
            " the header\n"
            "  passes those arguments swapped. `jm apply` refuses until they"
            " agree: reorder\n"
            "  the definition's parameters (and every call site), or restore"
            " the manifest's\n"
            "  order. See gh-2465."
        )
        print(f"  {_report.verdict('ORDER')}")
        print()

    # gh-1033: the stand-down, printed in the UNBUILT block's own place so a
    # reader meets it where they would have met the finding. `_orphans` is
    # empty here by construction, so without this the section is simply
    # absent — indistinguishable from a tree that was scanned and is clean.
    if _orphans_unchecked:
        print("UNCHECKED — the unbuilt-source scan did not run:")
        print(
            "  A build file enumerates its sources by wildcard, so whether a"
            " test/bench\n"
            "  source is compiled cannot be answered by reading. No UNBUILT"
            " finding above\n"
            "  means NOT CHECKED, not clean. Name the sources explicitly to"
            " put this tree\n"
            "  under the gate. See gh-806, gh-1033."
        )
        print()

    # gh-806: same "impossible to miss" treatment, and for the sharpest
    # version of the same reason — every other listing here describes
    # something that is visibly wrong somewhere. This one describes a tree
    # where `ctest` prints "100% tests passed" and `make bench` exits 0.
    if _orphans:
        print(
            f"UNBUILT ({len(_orphans)}) — test/bench source(s) no build "
            "file compiles:"
        )
        for o in _orphans:
            tag = " [status_allow]" if _orphan_allowed[o.rel] else ""
            note = (
                "not a declared component"
                if not o.declared
                else "declared, but its target is gone"
            )
            print(
                f"  {'~' if _orphan_allowed[o.rel] else '!'} {o.rel} "
                f"({o.lines} lines, {note}){tag}"
            )
        print(
            "  A renamed component leaves its old test/bench behind and a "
            "fresh scaffold\n  takes over the target — which passes, so "
            "nothing goes red. See gh-806."
        )
        print()

    # gh-2494: beside UNBUILT, the same failure from a third side -- the
    # source is compiled and the target builds; nothing runs it.
    if _unrun:
        print(
            f"UNRUN ({len(_unrun)}) — bench target(s) `jm bench` never runs:"
        )
        for u in _unrun:
            tag = " [status_allow]" if _unrun_allowed[u.key] else ""
            print(f"  {'~' if _unrun_allowed[u.key] else '!'} {u.key}{tag}")
        print(
            "  `jm bench` runs only bench_<s>_core for each benchmark it"
            " knows of, so these\n"
            "  build every time and their rows never reach a report. Rename"
            " one onto that\n"
            "  shape, or allow `<build file>:<target>` if something else"
            " runs it. See gh-2494."
        )
        print()

    # gh-1448 review, edge 3: a fragment whose header says jm regenerates it,
    # for an object that no longer declares `fragment = "generated"`. Apply
    # leaves it alone, so the header is false -- the "Hand-patches are
    # preserved" lie mirrored. Reported rather than gated: it is a claim to
    # correct, not drift between the manifest and the tree.
    from . import _adopt as _adopt_mod

    _stale_tok = _adopt_mod.stale_tokens(root, cfg)
    if _stale_tok:
        print(
            f"TOKEN WITHOUT KEY ({len(_stale_tok)}) — these say jm "
            "regenerates them, and it does not:"
        )
        for _p in _stale_tok:
            print(f"  {_report.bullet('TOKEN WITHOUT KEY')} {_p}")
        print(
            '  Their object no longer declares `fragment = "generated"`.\n'
            "  Restore the key, or delete the file and re-run `jm apply`."
        )
        print(f"  {_report.verdict('TOKEN WITHOUT KEY')}")
        print()

    # gh-1502: advisory, printed under the CTOR block it sits beside -- both
    # read the same prototype -- and under --check too, since the exit code
    # deliberately does not carry it.
    if _example_drift:
        print(
            f"EXAMPLE ({len(_example_drift)}) — a header's @code example"
            " calls create() with the wrong arguments:"
        )
        for e in _example_drift:
            if e.order is not None:
                # gh-2465: the right names, in another order.
                print(
                    f"  ~ {e.rel}:{e.line}  {e.call}({e.order[0]}),"
                    f" declared ({e.order[1]})"
                )
                continue
            print(
                f"  ~ {e.rel}:{e.line}  {e.call}() given {e.passed},"
                f" declared {e.declared}"
            )
        print(
            "  Advisory: the example is your text and jm does not rewrite"
            " it. Update the\n"
            "  call to match the declaration."
        )
        print(f"  {_report.verdict('EXAMPLE')}")
        print()

    # gh-2954: printed under --check too, since the exit code does not
    # carry it.
    if _unlinked:
        print(
            f"UNLINKED INCLUDE ({len(_unlinked)}) — a public header holds an"
            " include jm will not remove:"
        )
        for p, ln, _dep, why, _hdr in _unlinked:
            print(f"  ~ {p}:{ln}  {why}")
        print(
            "  Advisory: jm removes only a dependency's header in quotes"
            " tagged\n"
            "  `/* jm:depends_on <name> */`, and never a param header's"
            " `/* jm:header <path> */`\n"
            "  (it cannot prove nothing uses it). Delete the line yourself"
            " once nothing does;\n"
            "  if the header needs a dependency's, the dependency is not"
            " test_only."
        )
        print(f"  {_report.verdict('UNLINKED INCLUDE')}")
        print()

    # gh-3003: printed under --check too, as UNLINKED INCLUDE is.
    if _omitted:
        print(
            f"OMITTED HEADER ({len(_omitted)}) — a param's header that is not"
            " there, so jm wrote no #include of it:"
        )
        for *_row, note in _omitted:
            print(f"  ~ {note}")
        print(f"  {_report.verdict('OMITTED HEADER')}")
        print()

    # gh-806: advisory, and printed beside the orphans because they are the
    # same discovery from opposite ends — one target covers nothing because
    # its content moved, the other because it never had any.
    if _silent:
        print(
            f"SILENT ({len(_silent)}) — benchmark(s) that record no "
            "measurement:"
        )
        for s in _silent:
            # gh-1034: a module's benchmark never had a step() to miss, so
            # the object wording is a non sequitur about it. Same order as
            # `SilentBench.describe`, which is the peer of this string —
            # they are two renderings of one fact and drift if only one
            # learns a new case.
            if s.functions:
                detail = f"{s.functions} function(s), none timed yet"
            elif s.methods:
                detail = f"{s.methods} method(s), none benchable"
            else:
                detail = "no step(), no methods"
            print(f"  ~ {s.rel} ({detail})")
        print(
            '  These build, run, exit 0 and write an empty "benchmarks": [].'
        )
        print(f"  {_report.verdict('SILENT')}")
        print()

    # gh-2459: jm's record of what it placed, not yet written -- a project
    # last applied by a jm before the record. Its own words, and no gate:
    # the record is jm's state, not a definition the manifest lacks.
    if INC.unrecorded(cfg):
        print(
            "RECORD — jm has not yet recorded where it placed this"
            " project's files\n  ([project] applied_layout, [module.X]"
            " applied_package); the next `jm apply`\n  records them."
        )
        print(f"  {_report.verdict('RECORD')}")
        print()

    # gh-2459: a component found at neither its place nor the place jm
    # recorded putting it. Advice: jm moves only from its own record.
    _misplaced = INC.misplaced(root, cfg)
    if _misplaced:
        print(
            f"ADVICE ({len(_misplaced)}) — file(s) at a place jm has no"
            " record of putting them:"
        )
        for _name, _found, _want in _misplaced:
            print(f"  ? {_found}  ({_name}: the manifest puts it at {_want})")
        print(
            "  jm moves a file only from where it recorded placing it"
            " ([project] applied_layout,\n  [module.X] applied_package)."
            " Move these yourself, or declare the layout or\n  package they"
            " were placed under."
        )
        print(f"  {_report.verdict('ADVICE')}")
        print()

    # gh-1472: a file jm has renamed, still under its old name. `apply` holds
    # the new one back rather than create a default beside it, so this is
    # the one place a reader learns the rename is waiting.
    # gh-2488: both asked of the snapshot the drift above was read from.
    _superseded = superseded_pairs
    if _superseded:
        print(f"SUPERSEDED ({len(_superseded)}) — file(s) jm has renamed:")
        for _old, _new in _superseded:
            print(f"  → {_old}  ({_new})")
            print(f"    {_apply.superseded_advice(root, _old, _new)}")
        # gh-2429: a move `apply` makes is drift (counted as `moved`);
        # only the renames left for `upgrade` are not.
        _moves = relocating_pairs
        if set(_superseded) <= _moves:
            print("  `jm apply` makes these moves.")
            print(f"  {_report.verdict('SUPERSEDED')}")
        elif _moves:
            print("  `jm apply` makes the native moves.")
            print(f"  Those: {_report.verdict('SUPERSEDED')}")
            _rest = _report.verdict("SUPERSEDED", counted=False)
            print(f"  The rest: {_rest}")
        else:
            print(f"  {_report.verdict('SUPERSEDED', counted=False)}")
        print()

    # gh-785: printed on both paths and under --check. The strongest case
    # for that treatment of any section here — this is the only finding whose
    # window closes when you act on the report, because the command that
    # clears it is the command that destroys the evidence.
    if unparseable_entries:
        _n = sum(len(names) for *_x, names in unparseable_entries)
        print(
            f"UNPARSEABLE ({len(unparseable_entries)}) — .pyi file(s) that "
            f"do not parse, holding {_n} hand-written member(s):"
        )
        for path, lineno, msg, names in unparseable_entries:
            print(f"  ! {path}: line {lineno}: {msg}")
            for name in names:
                print(f"      - {name}")
        print(
            "  jm finds a stub's members with `ast`, so a stub it cannot "
            "parse has none to\n  find and the next `jm apply` renders over "
            "them. Fix the syntax error first\n  and every `# jm:hand` / "
            "`manual_stub` member survives; run `jm apply` first and\n  they "
            "are gone. See gh-785."
        )
        print(f"  {_report.verdict('UNPARSEABLE')}")
        print()

    # gh-442: same "impossible to miss" treatment as DROPPED — this is a
    # static doc-consistency check, not a diff of what apply would write,
    # so it prints even when every managed file is otherwise OK.
    if drift_entries:
        print(
            f"DRIFT ({len(drift_entries)}) — init-param default disagrees "
            "between the manifest and the header's own doc:"
        )
        for obj, name, m_dflt, h_dflt in drift_entries:
            print(
                f"  ! {obj}.{name}: manifest={m_dflt!r} header={h_dflt!r} "
                f"({INC.core_rel(obj, cfg)})"
            )
        print(
            "  One of these is stale — jm can't tell which; update the "
            "manifest default or the header doc to match. See gh-442."
        )
        print()

    # gh-1141: the same treatment, for the same reason — a static comparison
    # against the tree, which no diff of what `apply` would write can show,
    # because `apply` writes none of these files.
    if version_entries:
        print(
            f"VERSION ({len(version_entries)}) — generated copies of "
            "`[project] version` disagree with it:"
        )
        for v in version_entries:
            print(f"  ! {v.rel}: {v.found!r} (manifest says {v.expected!r})")
        # #2102: the advice names the one command that writes every copy
        # (gh-2069), once per side the author might keep. The manifest is
        # not always the right one: a release bumps `pyproject.toml` and
        # never the manifest, so a copy can be the true value.
        expected = version_entries[0].expected
        print(
            "  One side is stale — jm can't tell which, so `apply` rewrites "
            "neither. Keep one side with\n  `jm config version`, which "
            "writes it into every copy:"
        )
        print(f"    `jm config version {expected}`   keep the manifest")
        for found in dict.fromkeys(
            v.found for v in version_entries if v.found != expected
        ):
            print(f"    `jm config version {found}`   keep that copy")
        print(
            "  Note `<pkg>_version()` in `native/src/<pkg>_lib.c` is a C "
            "API: a linking consumer is\n  told this value. See gh-1141."
        )
        print()

    # gh-1154: same treatment again — a static reading of the manifest that
    # no diff of what `apply` would write can show.
    if manifest_doc_entries:
        print(
            f"DOC ({len(manifest_doc_entries)}) — manifest `doc` value(s) "
            "that do not render as written:"
        )
        for d in manifest_doc_entries:
            print(f"  ! {d.where}: {_doc_mod.manifest_doc_reason(d)}")
        _doc_kinds = {d.kind for d in manifest_doc_entries}
        if "duplicated" in _doc_kinds:
            print(
                "  jm GENERATES the numpy sections from the manifest, so an "
                "author-written block\n  does not merge with them — it "
                "duplicates them. Write the full docstring as\n  Doxygen "
                "above the declaration in the component's `_core.h` — "
                "@brief/@param/@return/@code\n  render a complete numpy "
                "docstring, doctest included, and survive `apply`.\n  See "
                "gh-1154, and gh-1164 for what each face actually does."
            )
        if "shadowed" in _doc_kinds:
            # gh-1703: the remedy is the one `manifest_doc_advice` builds on.
            print(
                f"  {_doc_mod.manifest_doc_remedy('shadowed')}.\n"
                "  See gh-1703."
            )
        print()

    # gh-1142: same treatment. A `DO NOT EDIT` file describing a rendezvous
    # that no longer exists is exactly the kind of thing no diff can show,
    # because there is nothing for `apply` to compare it against.
    if _orphan_pg:
        print(
            f"ORPHAN ({len(_orphan_pg)}) — process-global contract header(s) "
            "for a component that no longer declares it:"
        )
        for rel in _orphan_pg:
            print(f"  ! {rel}")
        print(
            "  The rendezvous these describe was stripped from every "
            "generated PyInit_ when\n  `process_global` was removed, so the "
            "header now names a publisher that does not\n  publish. jm does "
            "not delete files — remove it yourself, or re-declare\n  "
            "`process_global` if dropping it was the mistake. See gh-1142."
        )
        print()

    # gh-2316: same treatment, and the same reason no diff can show it.
    if _declined_bench:
        print(
            f"DECLINED ({len(_declined_bench)}) — Python benchmark(s) for an "
            "object that declares `no_python_bench`:"
        )
        for rel in _declined_bench:
            print(f"  ! {rel}")
        print(
            "  The manifest says this object has no Python benchmark, so "
            "jm no longer\n  renders or reconciles the file. jm does not "
            "delete files — remove it\n  yourself, or drop "
            "`no_python_bench` if declining it was the mistake.\n"
            "  See gh-2316."
        )
        print()

    # gh-1983: same treatment, and the same reason no diff can show it.
    if _orphan_frag:
        print(
            f"ORPHAN ({len(_orphan_frag)}) — binding fragment(s) no member "
            "of their module owns:"
        )
        for rel in _orphan_frag:
            print(f"  ! {rel}")
        print(
            "  Nothing compiles it now, but adding a member of that name "
            "again would keep it,\n  and the new member would call the old "
            "one's C. jm does not delete files —\n  remove it yourself "
            "(`jm remove` does since gh-2516). See gh-1983."
        )
        print()

    # gh-921: deliberately NOT the "impossible to miss" treatment the three
    # sections around it get. Nothing here is broken — gh-920 made this seam
    # safe, and the allocation is the historical clamped one, which is correct
    # for a bound that cannot see the call. What is wrong is only that the
    # author asked for something else and was not told they did not get it.
    #
    # So it prints under a plain `jm status` and nowhere else: not counted in
    # `drift_count`, not gating `--check`, and not among the conditions that
    # take the summary out of its "OK — up to date" branch. A note that failed
    # a gate would be a warning, and this one cannot be wrong in the direction
    # that would earn that — see `_object.inert_pass_capacity`.
    if undeclared_mo_entries and not check:
        print(
            f"NOTE ({len(undeclared_mo_entries)}) — a list of records names"
            " a max_out_fn its header does not declare:"
        )
        for obj, name, mo in undeclared_mo_entries:
            print(f"  . {obj}.{name}: {mo}() is not declared")
        print(
            "  Until it is, the method keeps its fixed max_results buffer"
            " (gh-2184): declare\n  and define it to size each call."
            " See gh-2680."
        )
        print(f"  {_report.verdict('NOTE')}")
        print()

    if inert_cap_entries and not check:
        print(
            f"NOTE ({len(inert_cap_entries)}) — `pass_capacity` is set but "
            "cannot take effect:"
        )
        for obj, name, c_fn in inert_cap_entries:
            # gh-2680: the capacity function the binding calls, named or
            # derived, through the one spelling.
            _mo = next(
                C.method_max_out_symbol(CSYM.stem(cfg, obj), m)
                for m in C.methods(cfg, obj)
                if m.get("name") == name
            )
            print(
                f"  . {obj}.{name}: {_mo}(state) cannot see the "
                f"call, so the\n"
                f"      allocation stays clamped to max(max_out, n)."
            )
        print(
            "  These are safe — a bound that cannot see the call is not "
            "trusted as a per-call\n"
            "  one (gh-920), so nothing truncates. But the exact allocation "
            "the opt-in asks for\n"
            "  is not what you get. Give max_out the count (gh-607) for the "
            "exact allocation,\n"
            "  or declare `exact_max_out` if the bound really is "
            "call-independent."
        )
        print(f"  {_report.verdict('NOTE')}")
        print()

    # gh-612: same "impossible to miss" treatment as DROPPED and DRIFT, and
    # for the same reason — nothing downstream can see it. The `.pyi` is
    # rendered from the manifest, so it documents the constructor the
    # manifest describes while the compiled extension parses the one the
    # fragment has. Both spellings compile, both import, and a type checker
    # blesses the call that raises: doppler's `CorrDetector2D(ref, 1, 0, 3,
    # "median")` shipped in 0.38.1 as a `TypeError` its own stub endorsed.
    # gh-1290: the same treatment, for the same reason one level in. The
    # `.pyi` is rendered from the manifest and declares every `result_field`;
    # the struct sequence the extension builds has room for the fields the
    # fragment was generated with. A reader gets `DevRec(a, b)` from `help()`
    # -- gh-1267 refreshes the descriptor's DOC -- and an AttributeError from
    # `.b`, with the arity beside the doc still saying 1.
    if record_entries:
        print(
            f"RECORDS ({len(record_entries)}) — a record's fields disagree "
            "with the manifest:"
        )
        for path, detail, _allowed in record_entries:
            print(f"  {'~' if _allowed else '!'} {path}")
            print(f"      {detail}")
            if _allowed:
                print(f"      {_report.allowed_note('RECORDS')}")
        print(
            "  The .pyi promises every declared field; the extension builds "
            "the sequence\n"
            "  the fragment was generated with, so `.field` raises "
            "AttributeError on a name\n"
            "  a type checker blesses. jm will not grow the table on its "
            "own: the field row,\n"
            "  the descriptor arity and the SET_ITEM calls are regenerated "
            "with the wrapper\n"
            "  body, and a table grown without the body leaves a slot "
            "nothing sets. Delete\n"
            "  the record's wrapper and its row and re-run `just-makeit "
            "apply` to regenerate\n"
            "  that member alone, or keep the binding in an _extra.c."
        )
        print()

    if property_entries:
        print(
            f"PROPERTY STATUS ({len(property_entries)}) — a wrapper drops "
            "a status the manifest declares:"
        )
        for path, detail, _allowed in property_entries:
            print(f"  {'~' if _allowed else '!'} {path}")
            print(f"      {detail}")
            if _allowed:
                print(f"      {_report.allowed_note('PROPERTY STATUS')}")
        print(
            "  `jm apply` refuses these: the fragment is yours, so jm will "
            "not rewrite a\n"
            "  wrapper in it. Delete each wrapper and its PyGetSetDef row "
            "and re-run\n"
            "  `jm apply` to receive jm's render, or make it raise on a "
            "non-zero return."
        )
        print()

    if diagnostic_entries:
        print(
            f"DIAGNOSTICS ({len(diagnostic_entries)}) — a constructor raises "
            "or warns what the manifest no longer declares:"
        )
        for path, detail, _allowed in diagnostic_entries:
            print(f"  {'~' if _allowed else '!'} {path}")
            print(f"      {detail}")
            if _allowed:
                print(f"      {_report.allowed_note('DIAGNOSTICS')}")
        print(
            textwrap.fill(
                "The .pyi documents the manifest's exception and warnings; "
                "the extension raises the ones its constructor was rendered "
                "with. `jm apply` re-renders a constructor that is otherwise "
                "jm's own (gh-2555). " + _docsync.INIT_DIAGNOSTICS_FIX,
                width=79,
                initial_indent="  ",
                subsequent_indent="  ",
            )
        )
        print()

    if kwargs_entries:
        print(
            f"KWARGS ({len(kwargs_entries)}) — the constructor's keyword "
            "arguments disagree with the manifest:"
        )
        for path, detail, _allowed in kwargs_entries:
            # gh-823: an exempted entry is listed, not hidden — marked the
            # way the ALLOWED section marks its own, so the exemptions are
            # auditable and one that has stopped diverging can be spotted
            # and removed. `!` gates, `~` does not.
            print(f"  {'~' if _allowed else '!'} {path}")
            print(f"      {detail}")
            if _allowed:
                print(f"      {_report.allowed_note('KWARGS')}")
        print(
            "  The .pyi is generated from the manifest and the extension is "
            "not, so the\n"
            "  stub advertises a signature the compiled object rejects — a "
            "keyword that\n"
            "  raises TypeError, or positionals that bind to the wrong "
            "fields and do not.\n"
            "  jm regenerates a kwlist only with the body it belongs to, so"
            " there is\n"
            "  nothing to run — reconcile the manifest with the binding, or"
            " move the\n"
            "  hand-written constructor into an _extra.c. See gh-612."
        )
        print(f"  {_report.verdict('KWARGS')}")
        print()

    n_missing = sum(1 for e in drift if e[1] == "missing")
    n_stale = sum(1 for e in drift if e[1] == "stale")
    n_moved = sum(1 for e in drift if e[1] == "moved")

    # gh-823: a drifted constructor is no longer merely *qualified* in the
    # "OK" line — it leaves that branch entirely. jm detected this condition,
    # named the file and named the reordering on every single apply, and
    # doppler still shipped a public constructor that raises when called as
    # documented, because the finding arrived inside a block of a dozen
    # warnings about fragments that were fine. A summary that opens "OK — up
    # to date" is what a reader takes away, and the exit code is what CI
    # takes away; both said fine.
    # gh-1922: and the branch is the exit code's own question, asked of the
    # one table. It was a second hand-kept list of the gating findings, which
    # lacked STRICT EXAMPLES: "OK — up to date" above an exit of 1. Allowed
    # findings count 0 and so land here, each qualified below -- exempt from
    # the gate is not the same as in sync (gh-767).
    if not drift_count:
        suffix = f" ({len(allowed)} allowed)" if allowed else ""
        # gh-767: "up to date" must not be said over files the generator no
        # longer agrees with, even though they are not drift and `apply`
        # cannot fix them. Qualify rather than stay silent.
        _unrec = (
            f"; {len(unreconciled_entries)} unreconciled"
            if unreconciled_entries
            else ""
        )
        # gh-612 qualified this line with a kwargs-drift count. gh-823 takes
        # a *gating* drift out of the branch entirely, so there is nothing to
        # qualify for that case — but an ALLOWED one still lands here, and an
        # unqualified "up to date" over a constructor the generator disagrees
        # with is the exact claim gh-767 established jm must not make. Being
        # exempt from the gate is not the same as being in sync.
        _kw_allowed = sum(1 for e in kwargs_entries if e[2])
        _kw = f"; {_kw_allowed} kwargs-drift (allowed)" if _kw_allowed else ""
        # gh-806: an exempted orphan is still a file nothing compiles, and
        # gh-767's rule applies unchanged — exempt from the gate is not the
        # same as in sync. A silent benchmark qualifies the line too: the
        # project is in sync and one of its bench targets measures nothing.
        _orph = f"; {len(_orphans)} unbuilt (allowed)" if _orphans else ""
        # gh-2494: the same qualification for an allowed unrun benchmark.
        _orph += f"; {len(_unrun)} unrun (allowed)" if _unrun else ""
        # gh-1033: and the case where there is no count to give because
        # nothing was counted. gh-767's rule reaches this too — "up to date"
        # must not be said over a check that did not run, and here the reader
        # has no other signal at all: the UNBUILT section is absent for the
        # same reason it is absent over a clean tree.
        _unch = "; unbuilt not checked" if _orphans_unchecked else ""
        _sil = f"; {len(_silent)} silent bench" if _silent else ""
        # gh-1502: on gh-767's rule, as `_sil` beside it.
        _sil += (
            f"; {len(_example_drift)} stale example" if _example_drift else ""
        )
        _sil += f"; {len(_unlinked)} unlinked include" if _unlinked else ""
        _sil += f"; {len(_omitted)} omitted header" if _omitted else ""
        # gh-949: a file jm ships a newer version of is not "up to date",
        # even though `apply` cannot fix it. Same qualification as
        # `unreconciled` beside it, for the same gh-767 reason.
        _out = (
            f"; {len(outdated_entries)} outdated" if outdated_entries else ""
        ) + (f"; {len(root_fixes)} root-cmake" if root_fixes else "")
        # gh-1641: on gh-767's rule -- the bytes are not jm's render, so the
        # line says how, though the content is.
        _out += f"; {len(eol_entries)} line-endings" if eol_entries else ""
        # gh-1589: beside root-cmake, for its reason.
        _out += (
            f"; {len(packaging_entries)} packaging"
            if packaging_entries
            else ""
        )
        # gh-975: only an allowed one reaches this branch — an unsuppressed
        # anchor gap gates and never gets here. Named anyway, on gh-767's
        # rule: exempt from the gate is not the same as in sync, and this
        # exemption means jm is not maintaining wiring it believes it owns.
        _anch = (
            f"; {len(unanchored_entries)} unanchored (allowed)"
            if unanchored_entries
            else ""
        )
        # gh-984: same rule again — only an allowed one reaches here, and it
        # is named anyway. This exemption means the project's own targets are
        # what put its components in a library, which is worth saying out loud
        # beside a line that otherwise reads as jm vouching for the wiring.
        _wire = f"; {len(_unwired)} unwired (allowed)" if _unwired else ""
        # gh-949: name what was NOT compared.
        #
        # Deliberately not the word "NOTE", and deliberately not "stale":
        # gh-921's report already owns "NOTE" in this output and asserts it is
        # absent under --check, and gh-542 asserts "stale" is absent over a
        # clean tree. Reusing either token here made two unrelated tests fail
        # and would have made the output ambiguous for a reader too. `status` re-applies the manifest
        # to a scratch copy and diffs, and `apply` does not rewrite a
        # create-only file -- so those files are byte-identical in both trees
        # however many versions behind they are, and the diff is empty by
        # construction rather than by being current. Measured: a Makefile with
        # none of v0.58's targets, `jm apply`, then this line saying OK.
        #
        # gh-767's rule, one step further out. That established jm must not say
        # "up to date" over files the generator no longer agrees with; this is
        # files the generator never looked at. Qualifying is the same answer,
        # and the same reason -- the exit code alone is right and unread.
        #
        # The detection half then took half of this note's job away, and
        # widened the other half. jm's own create-only files are compared
        # now, against the replay tree, and reported as OUTDATED above. What
        # is still uncompared is the *author-owned* kind -- and that set is
        # much larger than this note first claimed. Measured on a plain
        # one-object project: 27 of 32 manifest-owned files are invisible to
        # the copy/diff, not the five this note used to name. Every file
        # `jm new` writes once, and everything scaffolded per object bar the
        # four glue files, is in it.
        print(
            f"OK — up to date; {ok_count} manifest-owned file(s) match"
            f"{suffix}{_unrec}{_kw}{_orph}{_unch}{_sil}{_out}{_anch}"
            f"{_wire}."
        )
        print(
            "  create-only files: jm's own — the Makefile, .clang-tidy,"
            " jm_test.h,\n"
            "        jm_bench.h, jm_perf.h, the common headers — are"
            " compared against\n"
            "        this jm's render and reported as OUTDATED. NOT"
            " compared: the ones\n"
            "        whose content is yours — _core.c, your C and Python"
            " tests, README,\n"
            "        pyproject.toml — which differ from their scaffold as"
            " soon as the\n"
            "        project is real. `apply` rewrites neither kind; see"
            " docs/upgrading.md."
        )
    else:
        print(
            f"summary: {ok_count} OK, {n_missing} missing, "
            f"{n_stale} stale"
            + (f", {n_moved} to move" if n_moved else "")
            + (
                f", {len(unreconciled_entries)} unreconciled"
                if unreconciled_entries
                else ""
            )
            + (f", {len(allowed)} allowed" if allowed else "")
            + (
                f", {n_dropped_files} dropped{_report.mark('DROPPED')}"
                if dropped_entries
                else ""
            )
            + (
                f", {len(drift_entries)} default-drift{_report.mark('DRIFT')}"
                if drift_entries
                else ""
            )
            + (
                f", {len(version_entries)} version-drift{_report.mark('VERSION')}"
                if version_entries
                else ""
            )
            # gh-1922: the one counted heading this line had no term for.
            + (
                f", {gating_counts['BACKEND']} backend-mismatch"
                f"{_report.mark('BACKEND')}"
                if gating_counts["BACKEND"]
                else ""
            )
            + (
                f", {len(_orphan_pg)} orphan-header{_report.mark('ORPHAN')}"
                if _orphan_pg
                else ""
            )
            + (
                f", {len(_declined_bench)} declined-bench{_report.mark('DECLINED')}"
                if _declined_bench
                else ""
            )
            + (
                f", {len(_orphan_frag)} orphan-fragment{_report.mark('ORPHAN')}"
                if _orphan_frag
                else ""
            )
            + (
                f", {sum(1 for e in record_entries if not e[2])} "
                f"record-drift{_report.mark('RECORDS')}"
                if any(not e[2] for e in record_entries)
                else ""
            )
            + (
                f", {sum(1 for e in property_entries if not e[2])} "
                f"property-status{_report.mark('PROPERTY STATUS')}"
                if any(not e[2] for e in property_entries)
                else ""
            )
            + (
                f", {sum(1 for e in diagnostic_entries if not e[2])} "
                f"diagnostics-drift{_report.mark('DIAGNOSTICS')}"
                if any(not e[2] for e in diagnostic_entries)
                else ""
            )
            + (
                f", {len(manifest_doc_entries)} doc-overflow{_report.mark('DOC')}"
                if manifest_doc_entries
                else ""
            )
            + (
                f", {sum(1 for e in kwargs_entries if not e[2])} kwargs-drift"
                f"{_report.mark('KWARGS')}"
                if any(not e[2] for e in kwargs_entries)
                else ""
            )
            # gh-806: in the one-line summary as well, because that line is
            # what a reader skims when --check has already told them the
            # exit code is 1.
            + (
                f", {sum(1 for o in _orphans if not _orphan_allowed[o.rel])}"
                f" unbuilt{_report.mark('UNBUILT')}"
                if any(not _orphan_allowed[o.rel] for o in _orphans)
                else ""
            )
            + (
                f", {sum(1 for u in _unrun if not _unrun_allowed[u.key])}"
                f" unrun{_report.mark('UNRUN')}"
                if any(not _unrun_allowed[u.key] for u in _unrun)
                else ""
            )
            # gh-1033: on this line too, and without a count — there is
            # nothing to count. Not marked `(!)`: a stand-down does not fail
            # the gate (no `jm apply` clears a wildcard), but a reader
            # skimming this line must not read the absent "unbuilt" term as
            # zero unbuilt sources.
            + (
                f", {len(_ctor_drift)} ctor-drift{_report.mark('CTOR')}"
                if _ctor_drift
                else ""
            )
            + (
                f", {len(_order_drift)} param-order{_report.mark('ORDER')}"
                if _order_drift
                else ""
            )
            + (
                f", {len(undefined_entries)} undefined"
                f"{_report.mark('UNDEFINED')}"
                if undefined_entries
                else ""
            )
            + (
                f", {len(family_entries)} family{_report.mark('FAMILY')}"
                if family_entries
                else ""
            )
            + (
                f", {len(_renumbered)} renumbered{_report.mark('RENUMBER')}"
                if _renumbered
                else ""
            )
            + (
                f", {len(_why_drift)} why-drift{_report.mark('WHY')}"
                if _why_drift
                else ""
            )
            + (
                f", {len(guard_entries)} missing-guard{_report.mark('GUARD')}"
                if guard_entries
                else ""
            )
            + (
                f", {sum(1 for _p, al in racing_entries if not al)}"
                " changed-during-run"
                f"{_report.mark('CHANGED WHILE STATUS RAN')}"
                if any(not al for _p, al in racing_entries)
                else ""
            )
            + (", unbuilt not checked" if _orphans_unchecked else "")
            + (f", {len(_silent)} silent bench" if _silent else "")
            + (
                f", {len(_example_drift)} stale example"
                if _example_drift
                else ""
            )
            + (f", {len(_unlinked)} unlinked include" if _unlinked else "")
            + (f", {len(_omitted)} omitted header" if _omitted else "")
            + (
                f", {len(unparseable_entries)} unparseable{_report.mark('UNPARSEABLE')}"
                if unparseable_entries
                else ""
            )
            # gh-949: on this line too. A tree can be drifting *and* behind,
            # and `jm apply` clears only the first — a reader who runs it and
            # re-checks would otherwise meet the OK line's version of this
            # for the first time on the second run.
            + (
                f", {len(outdated_entries)} outdated"
                if outdated_entries
                else ""
            )
            # gh-1459: beside `outdated`, for its reason.
            + (f", {len(root_fixes)} root-cmake" if root_fixes else "")
            # gh-1641: and the line-endings row, uncounted like it.
            + (f", {len(eol_entries)} line-endings" if eol_entries else "")
            # gh-1589: beside root-cmake, for its reason.
            + (
                f", {len(packaging_entries)} packaging"
                if packaging_entries
                else ""
            )
            # gh-975: with the gating mark, unlike `outdated` above it — this
            # one fails `--check` and `jm apply` does not clear it.
            + (
                f", {sum(1 for e in unanchored_entries if not e[2])}"
                f" unanchored{_report.mark('UNANCHORED')}"
                if any(not e[2] for e in unanchored_entries)
                else ""
            )
            # gh-984: on the skim line too, marked as gating. Whether
            # `jm apply` clears it is per core (gh-1626), so the UNWIRED
            # listing above says which, rather than this line.
            + (
                f", {_n_unwired} unwired{_report.mark('UNWIRED')}"
                if _n_unwired
                else ""
            )
            + (
                f", {len(_dangling)} dangling{_report.mark('DANGLING')}"
                if _dangling
                else ""
            )
            + (
                f", {len(_opt_outs)} unexplained opt-out(s)"
                f"{_report.mark('UNEXPLAINED OPT-OUT')}"
                if _opt_outs
                else ""
            )
            + (
                f", {_wide} over-width example(s)"
                f"{_report.mark('STRICT EXAMPLES')}"
                if gating_counts["STRICT EXAMPLES"]
                else ""
            )
            + "."
            # gh-1337: "never changes it" was false in the one direction
            # that matters -- gh-1294 taught apply to splice a declared
            # method's missing body, which is a change, to a sacred file, by
            # design. Stating the absolute made every appended line look
            # like a bug in the reader's own tree rather than the feature it
            # is; and when it WAS a bug (gh-1328) this line argued it had
            # not happened.
            # gh-1628: and only when a file of the author's IS stale -- the
            # same `_sacred` list the STALE listing above prints. On any
            # other drift this sentence described a file the report did not
            # name, so it read as a finding about the reader's own code.
            + (
                "\nYour `_core.c` is yours — apply only ADDS a definition "
                "the manifest declares and the file lacks, never rewriting "
                "or removing what you wrote; use `jm regenerate "
                "<component>` to rebuild one from the manifest."
                if _sacred
                else ""
            )
        )
        # gh-745: name the formatter *when there is drift to explain*. A
        # `c_style` project's most confusing failure is "stale in CI, clean
        # locally" on identical input, whose cause is two clang-format
        # versions — invisible unless something prints it. Only on the drift
        # path, so the clean summary keeps its exact wording.
        _fmt_note = _cfmt.format_version(cfg)
        if _fmt_note:
            print(
                f"\nGenerated C was formatted by: {_fmt_note.splitlines()[0]}"
                f"\n  ([project] c_format_command — pin it if this differs "
                f"between machines.)"
            )
        # gh-758: and the same failure one level meaner — not two machines,
        # two *directories* on one machine. `apply` formats its temp scaffold
        # from outside the project, so a CWD-dependent command formats the
        # two compared sides with two binaries and no amount of `apply`
        # clears the drift. Reported only alongside drift, like the version.
        # gh-772: and the same question of `py_format_command`, which had the
        # identical exposure and no detection at all. One renderer for both,
        # so the two reports cannot drift into describing the same cause
        # differently — and it covers the *fails to spawn* case that gh-758's
        # check returned "fine" for, which is the shape doppler's Python
        # command actually has.
        for _key, _dep in (
            (
                "c_format_command",
                _fmtprobe.cwd_dependence(root, C.c_format_command(cfg))
                if C.c_formatting_on(cfg)
                else None,
            ),
            ("py_format_command", _pyfmt.cwd_dependent(root, cfg)),
        ):
            if _dep:
                print(_fmtprobe.describe(_dep, _key, root))

    # gh-767: printed on both paths, and under `--check`, for the same reason
    # the `@code` count above is — a project can be perfectly in sync and
    # still carry binding fragments the generator no longer agrees with, and
    # "OK — up to date" without this line is the exact sentence that hid 58 of
    # them on doppler.
    if unreconciled_entries and check:
        _n_refresh = sum(
            1
            for e in unreconciled_entries
            if e[0] not in unreconciled_reasons and e[0] in refreshable
        )
        _lead = (
            f"\n{len(unreconciled_entries)} generated binding fragment(s) "
            f"differ from a full render."
        )
        if _n_refresh:
            print(
                f"{_lead}\n  {_n_refresh} of them `jm apply` rewrites in "
                f"place — run it. The rest differ in a\n  wrapper body, "
                f"which is yours and which apply never re-renders (gh-767)."
            )
        else:
            print(
                f"{_lead}\n  `jm apply` reconciles them member by member "
                f"(gh-767) but never re-renders a\n  wrapper body — that "
                f"part is yours."
            )
        print(f"  {_report.verdict('UNRECONCILED')}")
        print(
            "  A fragment can also have a finding under a heading of its own"
            " (GUARD,\n  KWARGS). Run `jm status` without --check to list"
            " them."
        )

    # gh-760: strict mode makes the count a gate. Opt-in and off by default,
    # so a project mid-sweep keeps today's behaviour; once it reaches zero,
    # this is what stops the next line. Still not *drift* — the stub
    # faithfully reflects the header and no `jm apply` clears it — so it is
    # counted separately and says so.
    if _wide:
        print(
            f"\n{_wide} authored @code line(s) exceed 79 columns in the "
            f"generated stubs.\n  "
            + "Fix them at the source — `jm apply` lists the sites and"
            " the per-line\n  budget."
            + (" strict_examples is on." if _strict else "")
        )
        print(f"  {_report.verdict('STRICT EXAMPLES', counted=_strict)}")

    # gh-773: `c_style` is the legacy spelling and, alone, is the one that
    # leaves the formatter to PATH — which is how the same input produces
    # different bytes on two machines and the gate flips red on a project
    # nobody changed. Printed on both paths and under --check: a project can
    # be perfectly in sync today and still be one CI image away from that.
    _proj = cfg.get("project", {})
    if _proj.get("c_style") and _proj.get("c_format_command") is None:
        print(
            "\nnote: [project] c_style is the legacy opt-in and names no "
            "formatter, so the\n  version resolves from PATH and may differ "
            "between here and CI. Declaring\n  c_format_command is the opt-in "
            "on its own now — replace it with e.g.\n"
            '    c_format_command = ["uvx", "clang-format==22.1.8"]'
        )

    return drift_count
